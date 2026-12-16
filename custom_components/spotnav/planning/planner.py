"""The Auto-price charging planner: pure arithmetic, no Home Assistant in it.

Prices are normalized onto a 15-minute grid of absolute instants, converted to the
area's major unit, taxed (energy tax and transfer fee in the minor unit, then VAT over
the sum), and exactly the needed whole slots are chosen for the lowest total cost: in at most the
configured number of contiguous runs, or, with automatic periods, weighing a start cost per run and
keeping every run at least half an hour long. A need the departure leaves no time
for is planned as best effort: every whole slot up to the departure, marked
[PlanResult.short_of_deadline]. Every failure is a named
[PlanResult.reason]. A slot nobody has published is never filled from another day: the
window ends in `insufficient_price_horizon` and `planning/price_wait.py` decides what next.

Pure: no `hass`, entity, service, timer, storage or network.
"""

from __future__ import annotations

import functools
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Final, Literal


from .. import time_zones
from ..core.electric import TN_VOLTS_BETWEEN_PHASES, power_kw
from ..pricing.relay_contract import PriceDocument
from ..pricing.tariff_schedule import band_from_window, TariffSchedule, TariffScheduleError


#: Contract version of the inputs, result and JSON fixtures. Bump when a field changes meaning.
CONTRACT_VERSION: Final = 1

STEP_MINUTES: Final = 15
SLOT_HOURS: Final = STEP_MINUTES / 60

HORIZON_HOURS: Final = 24

#: The farthest a dated departure may lie ahead, in local calendar days (the relay publishes one day
#: ahead, so a longer wait gains nothing). Enforced where a date is written; the planner trusts it.
MAX_DEPARTURE_DAYS_AHEAD: Final = 7

#: Bounds on the number of contiguous runs.
MIN_PERIODS: Final = 1
MAX_PERIODS: Final = 8

#: `max_periods` for automatic periods: no cap, a start cost per run and a shortest run instead.
AUTO_PERIODS: Final = None

#: What one more start costs under automatic periods, as energy at the window's mean effective price.
#: Each start costs something real (the car wakes, contactors close, the onboard charger ramps up, a cold
#: battery is heated again, one more cloud command can fail); a quarter of a kWh is the order of that loss.
#: Relative to the price level, so it means the same in every currency and market. At 11 kW (2.77 kWh a
#: quarter-hour) it bridges a gap quarter-hour up to about 9 % dearer than the slot it replaces, at 3.7 kW
#: up to about 27 %; a peak of twice the price, or of more than one dear quarter-hour, is never bridged.
START_COST_KWH: Final = 0.25

#: The shortest run under automatic periods, in quarter-hours (30 minutes); a need smaller than that is one run.
SHORTEST_BLOCK_SLOTS: Final = 2

#: The share of the planned power a car is counted on to draw for the energy above `learned_power.TAPER_PERCENT`
#: (`PlanRequest.taper_kwh`): near full a car slows down by itself. Measured on a Tesla at 11 kW from 93 % on: 57 %
#: on average, and less towards 100 %; half is on the safe side, where a block that starts earlier at the same price
#: costs nothing and a car short at the departure does.
TAPER_POWER_SHARE: Final = 0.5

#: Target-SoC slider bounds and its starting value.
DEFAULT_TARGET_SOC_PERCENT: Final = 80
ENERGY_SLIDER_MIN_KWH: Final = 1
ENERGY_SLIDER_MAX_KWH: Final = 100

EUR_RATE: Final = 1.0

#: Why no plan was produced, as a fact about the data. `unsupported_resolution` is not
#: here: `parse_day` refuses it upstream, so it is bad caller input and raises.
PlannerReason = Literal[
    "no_published_prices",
    "insufficient_price_horizon",
    "deadline_too_short",
    "missing_fx_rate",
]

TargetEnergyReason = Literal["ok", "unknown_capacity", "already_at_target"]

PlannerCode = Literal[
    "invalid_phases",
    "invalid_amps",
    "invalid_voltage",
    "invalid_energy",
    "invalid_consumption",
    "invalid_periods",
    "invalid_departure",
    "invalid_timestamp",
    "invalid_number",
    "invalid_fiscal",
    "area_mismatch",
    "timezone_mismatch",
    "no_documents",
    "invalid_target_soc",
] | PlannerReason


class PlannerInputError(ValueError):
    """A caller's input that cannot be planned against.

    [code] is the program-facing fact; the message is for the log. This boundary does
    not repair a bad caller, because every value here changes what gets charged.
    """

    def __init__(self, code: PlannerCode, message: str) -> None:
        super().__init__(message)
        self.code: PlannerCode = code


def _refuse(code: PlannerCode, message: str) -> None:
    raise PlannerInputError(code, message)


def _finite(value: Any, code: PlannerCode, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _refuse(code, f"{what} must be a number")
    number = float(value)
    if not math.isfinite(number):
        _refuse("invalid_number", f"{what} must be finite")
    return number


def _positive(value: Any, code: PlannerCode, what: str) -> float:
    number = _finite(value, code, what)
    if number <= 0:
        _refuse(code, f"{what} must be positive")
    return number


def _aware(moment: Any, what: str) -> datetime:
    if not isinstance(moment, datetime):
        _refuse("invalid_timestamp", f"{what} must be a datetime")
    if moment.tzinfo is None:
        _refuse("invalid_timestamp", f"{what} must be timezone-aware")
    return moment


#: The days a high-load window applies on, and the last ISO weekday (Monday 1) each takes in.
HIGH_LOAD_DAYS: Final = {"all": 7, "weekdays": 5, "mon_sat": 6}


def high_load_window_problem(days: Any, from_month: Any, to_month: Any, from_hour: Any, to_hour: Any) -> str | None:
    """Why these five fields are not a high-load window, or `None` when they are one.

    `days` is `all`, `weekdays` (Monday to Friday) or `mon_sat`. Months 1 to 12, both included, wrapping over the
    new year (11 to 3 is November to March; equal is one month; 1 to 12 is all year). Whole hours of the area's
    own clock: `from_hour` 0 to 23, `to_hour` 1 to 24; a `from_hour` after `to_hour` wraps over midnight (22 to 6),
    and an equal pair is no window. One rule for the planner and the stored settings, so the two cannot disagree.
    """
    if not isinstance(days, str) or days not in HIGH_LOAD_DAYS:
        return f"days must be one of {sorted(HIGH_LOAD_DAYS)}"
    for name, value, low, high in (
        ("from_month", from_month, 1, 12),
        ("to_month", to_month, 1, 12),
        ("from_hour", from_hour, 0, 23),
        ("to_hour", to_hour, 1, 24),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            return f"{name} must be a whole number"
        if not low <= value <= high:
            return f"{name} must be between {low} and {high}"
    if from_hour == to_hour:
        return "from_hour and to_hour must differ"
    return None


@dataclass(frozen=True, slots=True)
class HighLoadWindow:
    """The hours a time-of-use grid fee charges its high rate in (and, later, a demand charge counts).

    Whole hours of the area's own clock (`tz`) on some days of the week (`days`) in some months, as
    `high_load_window_problem` states. The hours of a window that wraps over midnight belong to the day they
    start on: 22-06 on weekdays holds Friday night until Saturday 06:00 and not Sunday night, and its morning
    hours take the month of the evening before. `tz` is the area's zone, set when the fees are resolved for an
    area; a stored window has none.

    `holidays` are the site's public holidays (`site/holidays.py`: a Workday sensor's days off, else the holiday
    calendar's), set beside `tz` when the window is resolved and never stored. A window on some days of the week
    (`weekdays`, `mon_sat`) leaves a holiday out as it leaves out a Sunday, as the operators bill ("helgfri
    vardag"); a night belongs to the day it starts on, so a holiday drops the night that starts on it. A window on
    all days keeps them. Without any (no source) a holiday counts as the weekday it falls on.
    """

    days: str = "weekdays"
    from_month: int = 11
    to_month: int = 3
    from_hour: int = 7
    to_hour: int = 19
    tz: str | None = None
    holidays: frozenset[date] = frozenset()

    def validated(self) -> HighLoadWindow:
        """The same window, once it names its zone and its fields are a window."""
        problem = high_load_window_problem(self.days, self.from_month, self.to_month, self.from_hour, self.to_hour)
        if problem is not None:
            _refuse("invalid_fiscal", f"high_load_window: {problem}")
        if not isinstance(self.tz, str) or time_zones.zone(self.tz) is None:
            _refuse("invalid_fiscal", "a high-load window needs the area's time zone")
        return self

    def contains(self, start: datetime) -> bool:
        """Whether the interval starting at this instant lies in the window, on the area's clock.

        Judged at the start: window edges are whole hours and every interval starts on a quarter-hour, so an
        interval is wholly inside or wholly outside. A 23- or 25-hour day needs no case of its own: the hour on
        the clock decides, and a wrapped window's morning hours are tested as the day before's.
        """
        return self.window_day(start) is not None

    def window_day(self, start: datetime) -> date | None:
        """The day (on the area's clock) whose window the interval starting at this instant lies in, or `None`
        when it lies outside the window (or the day is a holiday the window leaves out). A wrapped window's
        morning hours belong to the day before; every other hour to its own date. A demand charge's "different days" are these days (`planning/demand_charge.py`).
        """
        if self.tz is None:
            _refuse("invalid_fiscal", "a high-load window needs the area's time zone")
        local = _aware(start, "start").astimezone(time_zones.require_zone(self.tz))
        hour = local.hour
        day = local.date()
        if self.from_hour < self.to_hour:
            if not self.from_hour <= hour < self.to_hour:
                return None
        elif hour < self.to_hour:
            day -= timedelta(days=1)
        elif hour < self.from_hour:
            return None
        if day.isoweekday() > HIGH_LOAD_DAYS[self.days]:
            return None
        if self.days != "all" and day in self.holidays:
            return None
        if self.from_month <= self.to_month:
            in_months = self.from_month <= day.month <= self.to_month
        else:
            in_months = day.month >= self.from_month or day.month <= self.to_month
        return day if in_months else None


@dataclass(frozen=True, slots=True)
class FiscalChoice:
    """The fiscal controls, as the caller set them.

    `tax_enabled` with no `tax_minor_per_kwh` is invalid rather than zero: "no tax" and
    "unknown tax" differ and only one is plannable. VAT works the same way.
    """

    tax_enabled: bool = False
    tax_minor_per_kwh: float | None = None
    transfer_enabled: bool = False
    transfer_minor_per_kwh: float | None = None
    vat_enabled: bool = False
    vat_percent: float | None = None
    #: The grid fee's part that is a percentage of the spot price (some operators charge it), before VAT. It
    #: follows the spot price's sign: a negative spot price makes it negative too.
    transfer_percent_enabled: bool = False
    transfer_percent: float | None = None
    #: The grid fee inside the high-load window (a time-of-use tariff): it replaces the transfer fee there.
    transfer_high_enabled: bool = False
    transfer_high_minor_per_kwh: float | None = None
    #: The high-load window, with the area's zone; present exactly while the high-load fee is on.
    high_load_window: HighLoadWindow | None = None
    #: The electricity supplier's markup on each bought kWh ("påslag"), before VAT like the other fees.
    markup_enabled: bool = False
    markup_minor_per_kwh: float | None = None
    #: What a sold kWh earns beyond the spot price (the grid operator's credit for production plus or minus the
    #: supplier's terms), as it is paid out: never with VAT, and it may be negative. `None` is none. It prices no
    #: bought kWh (`effective_minor_per_kwh` leaves it out); the sell price (`sell_minor_per_kwh`) adds it.
    sell_adjustment_minor_per_kwh: float | None = None
    #: The grid fee by time band (`pricing/tariff_schedule.py`), with the area's zone and holidays: in a band its fee
    #: replaces the ordinary grid fee (and the high-load one); `None` for none.
    fee_bands: TariffSchedule | None = None
    #: A fixed price for each sold kWh (the area's minor unit per kWh, as paid out: no VAT), in place of the spot price
    #: and `sell_adjustment`: a feed-in tariff. `None` sells at spot.
    sell_fixed_minor_per_kwh: float | None = None
    #: Whether the price before these fees is a spot price, which says what a sold kWh earns. `False` for an all-in buy
    #: price (the area's `included` holds something, or a picked price sensor with VAT off,
    #: `pricing/price_source.py:PriceSource.fiscal`): what a sold kWh earns is then unknown (`sell_minor_per_kwh`).
    spot_price: bool = True

    def validated(self) -> FiscalChoice:
        """The same choice, once every enabled component has a usable value."""
        tax = _component("tax", self.tax_enabled, self.tax_minor_per_kwh)
        transfer = _component("transfer", self.transfer_enabled, self.transfer_minor_per_kwh)
        percent = _component("transfer_percent", self.transfer_percent_enabled, self.transfer_percent)
        high = _component("transfer_high", self.transfer_high_enabled, self.transfer_high_minor_per_kwh)
        markup = _component("markup", self.markup_enabled, self.markup_minor_per_kwh)
        sell = self.sell_adjustment_minor_per_kwh
        if sell is not None:
            sell = _finite(sell, "invalid_fiscal", "sell_adjustment_minor_per_kwh")
        window = None if self.high_load_window is None else self.high_load_window.validated()
        bands = None
        if self.fee_bands is not None:
            try:
                bands = self.fee_bands.validated(needs_zone=True)
            except TariffScheduleError as err:
                _refuse("invalid_fiscal", str(err))
        fixed = self.sell_fixed_minor_per_kwh
        if fixed is not None:
            fixed = _finite(fixed, "invalid_fiscal", "sell_fixed_minor_per_kwh")
        if high is not None and window is None:
            _refuse("invalid_fiscal", "the high-load grid fee is on but there is no high-load window")
        if high is None and window is not None:
            # The window prices nothing without the fee, and a window with no fee must not make a start required.
            _refuse("invalid_fiscal", "a high-load window was given without the high-load grid fee")
        # A zero VAT rate is legitimate (NO4); an absent one is not while VAT is on.
        vat: float | None = None
        if self.vat_enabled:
            if self.vat_percent is None:
                _refuse("invalid_fiscal", "VAT is enabled but no rate was given")
            vat = _finite(self.vat_percent, "invalid_fiscal", "vat_percent")
            if vat < 0:
                _refuse("invalid_fiscal", "vat_percent must not be negative")
        return FiscalChoice(
            tax_enabled=self.tax_enabled,
            tax_minor_per_kwh=tax,
            transfer_enabled=self.transfer_enabled,
            transfer_minor_per_kwh=transfer,
            vat_enabled=self.vat_enabled,
            vat_percent=vat,
            transfer_percent_enabled=self.transfer_percent_enabled,
            transfer_percent=percent,
            transfer_high_enabled=self.transfer_high_enabled,
            transfer_high_minor_per_kwh=high,
            high_load_window=window,
            markup_enabled=self.markup_enabled,
            markup_minor_per_kwh=markup,
            sell_adjustment_minor_per_kwh=sell,
            fee_bands=bands,
            sell_fixed_minor_per_kwh=fixed,
            spot_price=self.spot_price,
        )

    @property
    def sell_adjustment(self) -> float:
        """What a sold kWh earns beyond the spot price (minor per kWh, no VAT), zero for none."""
        return self.sell_adjustment_minor_per_kwh or 0.0

    def sell_minor_per_kwh(self, local_major_per_kwh: float, export_rate: float | None = None) -> float | None:
        """What a sold kWh earns in an interval at this price (minor per kWh, as paid out), the one rule every reader
        asks: the supplier's own export rate where it covers the interval ([export_rate]), else the fixed price where
        one is set, else the spot price plus `sell_adjustment`. `None` (unknown) where the price is no spot price: an
        all-in buy price says nothing of what a sold kWh earns, with `sell_adjustment` or without."""
        if export_rate is not None:
            return export_rate
        if self.sell_fixed_minor_per_kwh is not None:
            return self.sell_fixed_minor_per_kwh
        if not self.spot_price:
            return None
        return local_major_per_kwh * 100 + self.sell_adjustment

    @property
    def needs_start(self) -> bool:
        """Whether a price depends on when the interval is: a high-load window or a fee schedule is set."""
        return self.high_load_window is not None or self.fee_bands is not None

    @property
    def grid_fee_schedule(self) -> TariffSchedule | None:
        """Every band that replaces the ordinary grid fee somewhere, in the order they are tried: the fee schedule's
        bands, then the high-load window as one band (`tariff_schedule.band_from_window`) while its fee is on.
        `None` when neither is set: the ordinary grid fee holds at every hour."""
        return _grid_fee_schedule(
            self.fee_bands,
            self.high_load_window if self.transfer_high_enabled else None,
            self.transfer_high_minor_per_kwh,
        )


def _component(name: str, enabled: bool, value: float | None) -> float | None:
    """A fee's explicit value, or `None` when the component is switched off.

    A value given while the component is off is validated and then ignored, so a
    component can be switched off without clearing its field.
    """
    if value is None:
        if enabled:
            _refuse("invalid_fiscal", f"{name} is enabled but no value was given")
        return None
    number = _finite(value, "invalid_fiscal", f"{name}_minor_per_kwh")
    if number < 0:
        _refuse("invalid_fiscal", f"{name}_minor_per_kwh must not be negative")
    return number if enabled else None


@functools.lru_cache(maxsize=64)
def _grid_fee_schedule(
    bands: TariffSchedule | None, window: HighLoadWindow | None, high_fee: float | None
) -> TariffSchedule | None:
    """[bands] followed by the high-load window as one band (see `FiscalChoice.grid_fee_schedule`). Cached: a plan
    prices hundreds of intervals with one fiscal choice."""
    found = () if bands is None else bands.bands
    if window is not None and high_fee is not None:
        found = (*found, band_from_window(window, high_fee))
    if not found:
        return None
    tz = bands.tz if bands is not None else None
    holidays = bands.holidays if bands is not None else frozenset()
    if window is not None:
        tz = tz or window.tz
        holidays = holidays | window.holidays
    return TariffSchedule(found, tz, holidays)


def effective_minor_per_kwh(local_major_per_kwh: float, fiscal: FiscalChoice, start: datetime | None = None) -> float:
    """The price an interval is planned against, in the area's minor unit.

    The order is not commutative, which is why it lives in one function:
    local major x 100, + the supplier's markup, + energy tax,
    + transfer fee (a fee band's inside that band, the high-load one inside the high-load window),
    + the grid fee's percentage of the spot price (which follows the spot price's sign),
    x (1 + VAT / 100). VAT is last because it applies to the markup, the tax and the fees too. The percentage is
    of the spot price alone, never of the markup. What a sold kWh earns beyond spot is no part of it.

    `start` is the interval's start. It is required while a high-load window or a fee schedule is set: without it
    the fee in force is unknown, which is a refusal (`invalid_fiscal`), never the low fee. The high-load window is
    priced as the last band of the schedule (`FiscalChoice.grid_fee_schedule`).
    """
    spot_minor = local_major_per_kwh * 100
    minor = spot_minor
    if fiscal.markup_enabled and fiscal.markup_minor_per_kwh is not None:
        minor += fiscal.markup_minor_per_kwh
    if fiscal.tax_enabled and fiscal.tax_minor_per_kwh is not None:
        minor += fiscal.tax_minor_per_kwh
    transfer = fiscal.transfer_minor_per_kwh if fiscal.transfer_enabled else None
    if fiscal.needs_start:
        if start is None:
            _refuse("invalid_fiscal", "a high-load window or a fee schedule is set but the interval's start was not given")
        schedule = fiscal.grid_fee_schedule
        if schedule is not None:
            if schedule.tz is None:
                _refuse("invalid_fiscal", "a high-load window or a fee schedule needs the area's time zone")
            band = schedule.fee_at(_aware(start, "start"))
            if band is not None:
                transfer = band
    if transfer is not None:
        minor += transfer
    if fiscal.transfer_percent_enabled and fiscal.transfer_percent is not None:
        minor += spot_minor * fiscal.transfer_percent / 100
    if fiscal.vat_enabled and fiscal.vat_percent is not None:
        minor *= 1 + fiscal.vat_percent / 100
    return minor


def capped_power_kw(
    amps: int,
    phases: int,
    voltage_between_phases_v: float = TN_VOLTS_BETWEEN_PHASES,
    cap_kw: float | None = None,
) -> float:
    """[power_kw], or the power the car is known to really draw at that current when that is lower
    (`planning/learned_power.py`): what a plan counts on. A cap above the connector's power changes nothing."""
    planned = power_kw(amps, phases, voltage_between_phases_v)
    return planned if cap_kw is None else min(planned, cap_kw)


def energy_per_slot_kwh(
    amps: int,
    phases: int,
    voltage_between_phases_v: float = TN_VOLTS_BETWEEN_PHASES,
    cap_kw: float | None = None,
) -> float:
    """What one whole 15-minute slot delivers at that power (no more than `cap_kw`, when given)."""
    return capped_power_kw(amps, phases, voltage_between_phases_v, cap_kw) * SLOT_HOURS


#: A best-effort plan that falls short of the need by at most this share of it (percent) still reaches the departure:
#: the last of the needed slots would only have been partly used, and "will not be ready" with 40.1 of 40.2 kWh
#: planned reads as a fault. One percent is under one percent of the battery, below what the car's own level shows.
NEAR_ENOUGH_PERCENT: Final = 1.0

#: Decimals the slot count is rounded to before its ceiling (a nanoslot is far below any meter's resolution).
_SLOT_DIGITS: Final = 9


def slots_needed(
    requested_kwh: float,
    amps: int,
    phases: int,
    voltage_between_phases_v: float = TN_VOLTS_BETWEEN_PHASES,
    cap_kw: float | None = None,
) -> int:
    """How many whole slots the request needs, and never fewer than one.

    Delivered energy may exceed the request by up to one slot; rounding down would
    deliver less than asked for.
    """
    # Rounded before the ceiling: a need of exactly N slots must not become N + 1 through float noise in the division.
    quotient = round(
        requested_kwh / energy_per_slot_kwh(amps, phases, voltage_between_phases_v, cap_kw), _SLOT_DIGITS
    )
    return max(1, math.ceil(quotient))


@dataclass(frozen=True, slots=True)
class PlanningSlot:
    """One 15-minute slot of published price, on the absolute grid.

    `local_major_per_kwh` is the relay's EUR price times the day document's own rate.
    `source` names the document it came from, for diagnostics only, never arithmetic.
    """

    start: datetime
    local_major_per_kwh: float
    source: str

    @property
    def end(self) -> datetime:
        return self.start + timedelta(minutes=STEP_MINUTES)


@dataclass(frozen=True, slots=True)
class SelectedSlot:
    """One slot the plan chose, with both prices and where the price came from."""

    start: datetime
    end: datetime
    local_major_per_kwh: float
    effective_minor_per_kwh: float
    unpriced: bool
    source: str


def planning_slots(
    documents: tuple[PriceDocument, ...],
    *,
    currency: str,
    timezone: str,
) -> tuple[PlanningSlot, ...]:
    """Every document's prices on one absolute 15-minute grid, deduplicated and time-sorted.

    A 60-minute row becomes four equal slots; an unrepresentable resolution is refused.
    EUR has rate 1, a non-EUR area needs that day's own rate (else refused). When two
    documents cover an instant, the first in the caller's order wins. Sorting is by absolute
    time so DST nights stay correct.
    """
    if not documents:
        _refuse("no_documents", "the planner needs at least one price document")

    by_instant: dict[datetime, PlanningSlot] = {}
    # A display day cut from two market files is priced piece by piece, each with its own file's rate.
    for document in (piece for whole in documents for piece in whole.pieces()):
        resolution = document.resolution_minutes
        if STEP_MINUTES > resolution or resolution % STEP_MINUTES != 0:
            # Unreachable from `parse_day`; a forged document is bad input, not a data state.
            _refuse(
                "unsupported_resolution",
                f"a {resolution}-minute document cannot be represented on a {STEP_MINUTES}-minute grid",
            )
        per_row = resolution // STEP_MINUTES
        rate = _rate_for(document, currency)
        for index, euro in enumerate(document.prices):
            row_start = document.start_instant + timedelta(minutes=resolution) * index
            for step in range(per_row):
                start = row_start + timedelta(minutes=STEP_MINUTES) * step
                if start in by_instant:
                    continue
                by_instant[start] = PlanningSlot(
                    start=start,
                    local_major_per_kwh=euro * rate,
                    source=document.day.isoformat(),
                )
    return tuple(by_instant[start] for start in sorted(by_instant))


def _rate_for(document: PriceDocument, currency: str) -> float:
    """The day's own rate for the area's currency, or 1 for a euro area.

    A missing or unusable rate is a `missing_fx_rate` refusal, not a `KeyError` and
    not another day's number.
    """
    if currency.upper() == "EUR":
        return EUR_RATE
    rate = document.fx_rate(currency)
    if rate is None:
        _refuse(
            "missing_fx_rate",
            f"the {document.day.isoformat()} document has no {currency} rate",
        )
    if not math.isfinite(rate) or rate <= 0:
        _refuse("missing_fx_rate", f"the {document.day.isoformat()} {currency} rate is not usable")
    return rate


@dataclass(frozen=True, slots=True)
class PlanRequest:
    """Everything the planner needs, validated, with nothing read from anywhere.

    The identity fields (`area_id`, `timezone`, `currency`, units) are the
    catalogue's, passed in rather than looked up.
    """

    area_id: str
    timezone: str
    currency: str
    major_unit: str
    minor_unit: str
    documents: tuple[PriceDocument, ...]
    now: datetime
    phases: int
    amps: int
    requested_kwh: float
    consumption_kwh_per_10km: float
    fiscal: FiscalChoice = FiscalChoice()
    #: A hard cap on the runs (1 to 8), or `AUTO_PERIODS` (`None`): a start cost per run and a shortest run.
    max_periods: int | None = MIN_PERIODS
    departure: time | None = None
    #: The local date the departure falls on, or `None` for the next occurrence of `departure`. With a
    #: date the deadline is that wall time on that date and the horizon reaches it (up to 7 days), so
    #: intervals after the last published one are unknown, not absent.
    departure_date: date | None = None
    #: Latest instant a selected slot may end at, tighter than the departure or horizon.
    #: Lets `planning/price_wait.py` plan inside the priced part of the window.
    window_end: datetime | None = None
    #: The voltage between two phases (400 V TN, 230 V IT): what three-phase power is figured from.
    voltage_between_phases_v: float = TN_VOLTS_BETWEEN_PHASES
    #: The power this car is known to really draw at this current (`planning/learned_power.py`), or `None`:
    #: the plan counts on the lower of it and the current's power (`planned_kw`).
    power_cap_kw: float | None = None
    #: The most power a plan counts on per clock hour (the hour's start on the area's clock, any zone; kW, as
    #: `power_cap_kw`): what the site's import target leaves beside the house's expected load in that hour
    #: (`SiteCapacityController.import_target_plan_kw_by_hour`). An hour it does not name counts on `power_cap_kw`.
    #: `None` (or a cap the same in every hour of the window): the plan is exactly the one without it. With caps
    #: that differ the slots are chosen by energy (`_choose_by_energy`).
    power_cap_kw_by_hour: Mapping[datetime, float] | None = None
    #: The part of `requested_kwh` above `learned_power.TAPER_PERCENT`, which the car takes last and at
    #: `TAPER_POWER_SHARE` of the power (a target on a known level); `0.0` counts the whole need at full power. No more
    #: than `requested_kwh`.
    taper_kwh: float = 0.0

    @property
    def planned_kw(self) -> float:
        """The power the plan counts on: the current's, or the learned power when that is lower."""
        return capped_power_kw(self.amps, self.phases, self.voltage_between_phases_v, self.power_cap_kw)

    @property
    def full_power_kwh(self) -> float:
        """The energy that takes as long at full power as the need does with its end at `TAPER_POWER_SHARE`: what
        the slots are counted for."""
        return self.requested_kwh + self.taper_kwh * (1 / TAPER_POWER_SHARE - 1)

    def first_part(self, full_power_kwh: float) -> PlanRequest:
        """The request for the start of this charge that takes as long as `full_power_kwh` at full power (what must
        be bought before a publication, `price_wait`): the part below the taper first, then the taper's."""
        below = self.requested_kwh - self.taper_kwh
        if full_power_kwh <= below or self.taper_kwh <= 0:
            return replace(self, requested_kwh=full_power_kwh, taper_kwh=0.0)
        taper = min(self.taper_kwh, (full_power_kwh - below) * TAPER_POWER_SHARE)
        return replace(self, requested_kwh=below + taper, taper_kwh=taper)

    def validated(self) -> PlanRequest:
        """The same request, once every field is known to be plannable."""
        if self.phases not in (1, 3):
            _refuse("invalid_phases", "phases must be 1 or 3")
        if isinstance(self.amps, bool) or not isinstance(self.amps, int) or self.amps <= 0:
            _refuse("invalid_amps", "amps must be a positive whole number")
        if self.voltage_between_phases_v not in (230.0, 400.0):
            _refuse("invalid_voltage", "the voltage between phases must be 230 or 400")
        if self.max_periods is not AUTO_PERIODS and not MIN_PERIODS <= _as_int(self.max_periods) <= MAX_PERIODS:
            _refuse("invalid_periods", f"max_periods must be between {MIN_PERIODS} and {MAX_PERIODS}")
        _positive(self.requested_kwh, "invalid_energy", "requested_kwh")
        _positive(self.consumption_kwh_per_10km, "invalid_consumption", "consumption_kwh_per_10km")
        _aware(self.now, "now")
        if self.window_end is not None:
            _aware(self.window_end, "window_end")
        if self.power_cap_kw is not None:
            _positive(self.power_cap_kw, "invalid_number", "power_cap_kw")
        taper = _finite(self.taper_kwh, "invalid_energy", "taper_kwh")
        if taper < 0:
            _refuse("invalid_energy", "taper_kwh must not be negative")
        by_hour: dict[datetime, float] | None = None
        if self.power_cap_kw_by_hour is not None:
            if not isinstance(self.power_cap_kw_by_hour, Mapping):
                _refuse("invalid_number", "power_cap_kw_by_hour must map hour starts to kW")
            by_hour = {
                _aware(start, "power_cap_kw_by_hour").astimezone(timezone.utc): _positive(
                    cap, "invalid_number", "power_cap_kw_by_hour"
                )
                for start, cap in self.power_cap_kw_by_hour.items()
            }
        if self.departure is not None:
            if not isinstance(self.departure, time):
                _refuse("invalid_departure", "departure must be a wall time")
            if self.departure.tzinfo is not None:
                _refuse("invalid_departure", "departure must be an area-local wall time, not an instant")
            if not (0 <= self.departure.hour <= 23 and 0 <= self.departure.minute <= 59):
                _refuse("invalid_departure", "departure must be a valid time of day")
        if self.departure_date is not None:
            if self.departure is None:
                _refuse("invalid_departure", "a departure date needs a departure time")
            if not isinstance(self.departure_date, date) or isinstance(self.departure_date, datetime):
                _refuse("invalid_departure", "departure_date must be a calendar date")
        if time_zones.zone(self.timezone) is None:
            _refuse("timezone_mismatch", f"{self.timezone!r} is not a known timezone")
        for document in self.documents:
            if document.area_id != self.area_id:
                _refuse(
                    "area_mismatch",
                    f"a {document.area_id!r} document was given to a {self.area_id!r} plan",
                )
            if document.tz != self.timezone:
                _refuse(
                    "timezone_mismatch",
                    f"a document in {document.tz!r} was given to a plan in {self.timezone!r}",
                )
            if document.unit != "EUR/kWh":
                _refuse("invalid_number", f"a document priced in {document.unit!r} cannot be planned")
        return PlanRequest(
            area_id=self.area_id,
            timezone=self.timezone,
            currency=self.currency,
            major_unit=self.major_unit,
            minor_unit=self.minor_unit,
            documents=self.documents,
            now=self.now,
            phases=self.phases,
            amps=self.amps,
            requested_kwh=float(self.requested_kwh),
            consumption_kwh_per_10km=float(self.consumption_kwh_per_10km),
            fiscal=self.fiscal.validated(),
            max_periods=None if self.max_periods is AUTO_PERIODS else _as_int(self.max_periods),
            departure=self.departure,
            departure_date=self.departure_date,
            window_end=self.window_end,
            voltage_between_phases_v=float(self.voltage_between_phases_v),
            power_cap_kw=None if self.power_cap_kw is None else float(self.power_cap_kw),
            power_cap_kw_by_hour=by_hour or None,
            taper_kwh=min(float(taper), float(self.requested_kwh)),
        )


def _as_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _refuse("invalid_periods", "max_periods must be a whole number")
    return value


@dataclass(frozen=True, slots=True)
class PlanResult:
    """One plan, or the reason there is none; never `None` and never an exception.

    Every number is in the unit its name says: `estimated_cost` in the major unit,
    `effective_minor_per_kwh` in the minor unit, and `local_major_per_kwh` as the
    relay's price converted with the day's own rate and nothing added.
    """

    version: int
    area_id: str
    timezone: str
    currency: str
    major_unit: str
    minor_unit: str
    now: datetime
    reason: PlannerReason | None
    power_kw: float
    requested_kwh: float
    delivered_kwh: float
    distance_mil: float
    estimated_cost: float
    periods: tuple[tuple[datetime, datetime], ...]
    slots: tuple[SelectedSlot, ...]
    unpriced_slots: int
    priced_slots: int
    unpriced: bool
    slots_needed: int
    #: The candidate range the plan was chosen from; empty only for a refusal.
    horizon: tuple[HorizonInterval, ...] = ()
    #: The need cannot be met by the departure, so this is the best effort: every whole slot from the
    #: first usable one to the departure, `delivered_kwh` below `requested_kwh` (`_window`).
    short_of_deadline: bool = False
    #: What the same energy would cost charged from the first usable slot on, at the same power, in the major
    #: unit: what the plan is compared with ("against charging now"). `None` without a priced plan.
    now_cost: float | None = None
    #: The charge stops once the need is delivered (`ending_at_need`): `delivered_kwh` is the need, and the costs
    #: count the last slot only for the share of it the need takes.
    ends_at_need: bool = False
    #: Per slot of `slots`, what it delivers (kWh), when the slots differ (`PlanRequest.power_cap_kw_by_hour`);
    #: empty when every slot delivers `power_kw` for a quarter-hour. `power_kw` is then their mean.
    slot_kwh: tuple[float, ...] = ()
    #: With `slot_kwh`: the cost of charging now (`now_cost`) when the charge stops at its need, for
    #: `ending_at_need` (the run from the first usable slot need not have as many slots as the plan).
    now_cost_at_need: float | None = None
    #: The per-hour caps were set aside because their search would have been too large (`ENERGY_SEARCH_LIMIT`):
    #: the plan counts on `power_cap_kw` in every hour, as before them. Shown in the diagnostics.
    per_hour_caps_dropped: bool = False

    @property
    def has_plan(self) -> bool:
        return self.reason is None

    def _last_slot_kw(self) -> float:
        """The power the last slot counts on: `power_kw`, or that slot's own when the slots differ."""
        if self.slot_kwh and len(self.slot_kwh) == len(self.slots):
            return self.slot_kwh[-1] / SLOT_HOURS
        return self.power_kw

    def window_power_kw(self, start: datetime, end: datetime) -> float:
        """The mean power the plan counts on over its slots in `[start, end)` (a window it installed): `power_kw`
        when the slots do not differ or none lies there."""
        if not self.slot_kwh or len(self.slot_kwh) != len(self.slots):
            return self.power_kw
        inside = [kwh for slot, kwh in zip(self.slots, self.slot_kwh, strict=True) if start <= slot.start < end]
        return sum(inside) / (len(inside) * SLOT_HOURS) if inside else self.power_kw

    @property
    def need_met_at(self) -> datetime | None:
        """When a plan that stops at its need is expected to have delivered it: inside its last slot, by the share
        of that slot the need takes. `None` for a plan that runs its whole slots, or one whose need fills them."""
        if not self.ends_at_need or not self.periods or self.power_kw <= 0:
            return None
        extra = self.slots_needed * self.power_kw * SLOT_HOURS - self.delivered_kwh
        if extra <= _WHOLE_SLOTS_KWH:
            return None
        last_kw = self._last_slot_kw()
        if last_kw <= 0:
            return None
        return self.periods[-1][1] - timedelta(hours=extra / last_kw)

    @property
    def shown_periods(self) -> tuple[tuple[datetime, datetime], ...]:
        """The periods as a person is shown them: the last one ending where the need is expected to be met.
        Never what is installed, which keeps whole slots (the count ends the charge)."""
        met = self.need_met_at
        if met is None:
            return self.periods
        return (*self.periods[:-1], (self.periods[-1][0], met))


def first_start_for(documents: tuple[PriceDocument, ...], *, now: datetime, tz: str) -> datetime:
    """The first usable planning instant for `now`, on the grid `calculate_plan` uses.

    Mirrors the start of `calculate_plan` (kept in step by hand). Slots are built with
    `currency="EUR"` because only `start` is read and a real currency could make
    `planning_slots` refuse a document lacking its rate. Requires at least one document.
    """
    slots = planning_slots(documents, currency="EUR", timezone=tz)
    zone = time_zones.require_zone(tz)
    day_offset = slots[0].start.astimezone(zone).utcoffset() or timedelta(0)
    day_zone = timezone(day_offset)
    local_now = now.astimezone(day_zone)
    floored = local_now - timedelta(
        minutes=local_now.minute % STEP_MINUTES, seconds=local_now.second, microseconds=local_now.microsecond
    )
    return floored if floored >= local_now else floored + timedelta(minutes=STEP_MINUTES)


def departure_for(
    documents: tuple[PriceDocument, ...], *, now: datetime, tz: str, departure: time
) -> datetime:
    """`departure` resolved to the instant `calculate_plan` would use for this `now`.

    Composes `first_start_for` with `resolve_departure`; adds no policy of its own.
    """
    first_start = first_start_for(documents, now=now, tz=tz)
    return resolve_departure(now, tz, departure, first_start)


def resolve_departure(now: datetime, tz: str, departure: time, first_start: datetime) -> datetime:
    """The user's departure wall time as an absolute instant, in the area's own zone.

    A real area-local wall time, not a fixed offset (Stockholm's 03:30 on 2026-03-29 is
    01:30Z). It is built on the local date of `now`, or the next local date if not strictly
    after the first usable slot. An ambiguous time takes the earlier occurrence (cannot
    arrive late); a nonexistent one advances to the first valid instant after the gap.
    Compared as UTC instants, never wall datetimes.
    """
    zone = time_zones.require_zone(tz)
    local_now = now.astimezone(zone)
    for day in (local_now.date(), local_now.date() + timedelta(days=1)):
        moment = local_instant(day, departure, zone)
        if _as_utc(moment) > _as_utc(first_start):
            return moment
    # Unreachable for a real time of day; keeps a pathological zone answering.
    return local_instant(local_now.date() + timedelta(days=1), departure, zone)


def _as_utc(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc)


def local_instant(day: date, wall: time, zone) -> datetime:
    """One wall time on one local calendar date, resolved to a single instant.

    Real times are told from gap times by a round trip through UTC: if it does not
    return the same wall clock, the time does not exist and the first valid instant
    after the gap is used.
    """
    naive = datetime(day.year, day.month, day.day, wall.hour, wall.minute)
    candidate = naive.replace(tzinfo=zone)
    if candidate.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) == naive:
        # Real; `fold=0` picks the earlier occurrence of an ambiguous time.
        return candidate
    for minutes in range(1, 24 * 60):
        shifted = naive + timedelta(minutes=minutes)
        probe = shifted.replace(tzinfo=zone)
        if probe.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) == shifted:
            return probe
    return candidate


@dataclass(frozen=True, slots=True)
class HorizonInterval:
    """One candidate instant of a calculation, as the calculation saw it.

    The same normalized candidates `calculate_plan` chooses from, so a chart drawn
    from these rows and its plan cannot disagree.
    """

    start: datetime
    end: datetime
    utc_start: datetime
    utc_end: datetime
    day: date
    published_major_per_kwh: float
    effective_minor_per_kwh: float
    in_proposal: bool


def _candidates(
    slots: tuple[PlanningSlot, ...],
    *,
    first_start: datetime,
    required_end: datetime,
) -> tuple[list[PlanningSlot], PlannerReason | None]:
    """Every slot the calculation may choose from, always a published one.

    The single place the candidate range is built. A gap ends with
    `insufficient_price_horizon`; never a shorter list or another day's price.
    """
    candidates: list[PlanningSlot] = []
    published = {slot.start: slot for slot in slots}
    time_cursor = first_start
    while time_cursor < required_end:
        actual = published.get(time_cursor)
        if actual is None:
            return ([], "insufficient_price_horizon")
        candidates.append(actual)
        time_cursor += timedelta(minutes=STEP_MINUTES)
    return (candidates, None)


def _horizon(
    candidates: list[PlanningSlot],
    selected: tuple[PlanningSlot, ...],
    *,
    zone: Any,
    fiscal: FiscalChoice,
) -> tuple[HorizonInterval, ...]:
    """The candidate range as an immutable projection of what the calculation saw.

    `in_proposal` marks the instants the plan selected, which is what a chart shades.
    """
    chosen = {slot.start for slot in selected}
    rows: list[HorizonInterval] = []
    for slot in candidates:
        # Build bounds from the instant: wall-clock +15 min is not 15 elapsed minutes across
        # an offset transition, and an autumn repeated hour would fold two rows together.
        utc_start = slot.start.astimezone(timezone.utc)
        utc_end = utc_start + timedelta(minutes=STEP_MINUTES)
        local = utc_start.astimezone(zone)
        rows.append(
            HorizonInterval(
                start=local,
                end=utc_end.astimezone(zone),
                utc_start=utc_start,
                utc_end=utc_end,
                day=local.date(),
                published_major_per_kwh=slot.local_major_per_kwh,
                effective_minor_per_kwh=effective_minor_per_kwh(slot.local_major_per_kwh, fiscal, slot.start),
                in_proposal=slot.start in chosen,
            )
        )
    return tuple(rows)


@dataclass(frozen=True, slots=True)
class _Window:
    """The geometry of one calculation: where it starts, where it must end, how much it needs."""

    slots: tuple[PlanningSlot, ...]
    zone: Any
    first_start: datetime
    horizon: datetime
    #: Instant the charge must finish by (departure or tighter `window_end`); `None` if neither.
    deadline: datetime | None
    required_end: datetime
    needed: int
    per_slot: float
    #: The need does not fit before the departure: `needed` is every whole slot that does (best effort).
    short: bool = False
    #: What each slot of the window delivers (kWh, by its start) when the per-hour caps make them differ
    #: (`_varied_window`); `None` when every slot delivers `per_slot`. `needed` is then the run from the first
    #: usable slot that covers the need (or every slot, when short), not a count every plan takes.
    energies: Mapping[datetime, float] | None = None

    @property
    def end(self) -> datetime:
        """The last instant a selected slot may end at."""
        return self.deadline if self.deadline is not None else self.horizon

    def slot_kwh(self, start: datetime) -> float:
        """What the slot starting at `start` delivers."""
        if self.energies is None:
            return self.per_slot
        return self.energies.get(start, self.per_slot)


def _hour_of(start: datetime, zone: Any) -> datetime:
    """The start of the clock hour `start` falls in, on `zone`'s clock, as a UTC instant (the repeated autumn hour
    is two hours, as `planning/demand_charge.hour_start` counts them)."""
    local = start.astimezone(zone)
    return local.replace(minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def _slot_energies(
    request: PlanRequest, zone: Any, first_start: datetime, end: datetime, per_slot: float
) -> dict[datetime, float] | None:
    """What each slot in `[first_start, end)` delivers under the per-hour caps, or `None` when there are none or every
    slot delivers `per_slot` (the plan is then exactly the one without them)."""
    by_hour = request.power_cap_kw_by_hour
    if not by_hour:
        return None
    step = timedelta(minutes=STEP_MINUTES)
    energies: dict[datetime, float] = {}
    cursor = first_start
    differs = False
    while cursor < end:
        cap = by_hour.get(_hour_of(cursor, zone), request.power_cap_kw)
        kwh = (
            0.0
            if cap is not None and cap <= PAUSED_CAP_KW
            else energy_per_slot_kwh(request.amps, request.phases, request.voltage_between_phases_v, cap)
        )
        energies[cursor] = kwh
        differs = differs or kwh != per_slot
        cursor += step
    return energies if differs else None


#: Below this (kWh) a sum of slots counts as covering the need (float noise, as `_SLOT_DIGITS`).
_COVER_EPSILON_KWH: Final = 1e-9


def _tapered(energies: Sequence[float], request: PlanRequest, per_slot: float) -> list[float]:
    """What slots in time order deliver when the charge's last `request.taper_kwh` goes at `TAPER_POWER_SHARE` of the
    planned power (`per_slot`, a whole slot's energy at it): each slot at its own energy until the need below the taper
    is in, then at the lower of its own and that share, as the car near full takes it (also past the need, where a
    plan's whole slots run on). Without a taper, the slots' own energies."""
    if request.taper_kwh <= 0:
        return list(energies)
    below = request.requested_kwh - request.taper_kwh
    out: list[float] = []
    for own in energies:
        slow = min(own, per_slot * TAPER_POWER_SHARE)
        if below >= own:
            out.append(own)
            below -= own
        elif below > 0:
            out.append(below + (1 - below / own) * slow)
            below = 0.0
        else:
            out.append(slow)
    return out


def _varied_window(
    request: PlanRequest,
    *,
    zone: Any,
    slots: tuple[PlanningSlot, ...],
    first_start: datetime,
    horizon: datetime,
    deadline: datetime | None,
    departure_deadline: datetime | None,
    per_slot: float,
) -> _Window | PlannerReason | None:
    """The window when per-hour caps make the slots deliver different energy, `None` when they do not (the
    window is then the one without them). The same rules as `_window`, reckoned in energy instead of a slot count:
    no deadline needs the horizon to hold the need; a deadline the need does not fit before is the best effort
    (every whole slot up to it) when it is the departure, else refused; the prices needed reach the deadline's last
    slot boundary."""
    step = timedelta(minutes=STEP_MINUTES)
    # With a taper the need is the energy that takes as long at full power: the slots are capped in the hour, and a
    # cap below the taper's power slows the end down less, so this is never too little.
    need = request.full_power_kwh
    if deadline is None:
        energies = _slot_energies(request, zone, first_start, horizon, per_slot)
        if energies is None:
            return None
        if sum(energies.values()) < need - _COVER_EPSILON_KWH:
            return "insufficient_price_horizon"
        required_end = horizon
    else:
        last_end = first_start + step * ((deadline.astimezone(timezone.utc) - first_start) // step)
        bound = min(last_end, horizon)
        energies = _slot_energies(request, zone, first_start, max(bound, first_start), per_slot)
        if energies is None:
            return None
        if sum(energies.values()) < need - _COVER_EPSILON_KWH:
            if departure_deadline is None or deadline != departure_deadline:
                return "deadline_too_short"
            fit = (bound - first_start) // step
            if fit < 1:
                return "deadline_too_short"
            return _Window(
                slots=slots,
                zone=zone,
                first_start=first_start,
                horizon=horizon,
                deadline=deadline,
                required_end=first_start + step * fit,
                needed=fit,
                per_slot=per_slot,
                short=True,
                energies=energies,
            )
        # The deadline lies within the horizon (a dated departure stretches the horizon to it), so the prices needed
        # reach its last slot boundary, as `_window`'s latest start's run does.
        required_end = bound
    needed = 0
    covered = 0.0
    cursor = first_start
    while covered < need - _COVER_EPSILON_KWH and cursor in energies:
        covered += energies[cursor]
        needed += 1
        cursor += step
    return _Window(
        slots=slots,
        zone=zone,
        first_start=first_start,
        horizon=horizon,
        deadline=deadline,
        required_end=required_end,
        needed=needed,
        per_slot=per_slot,
        energies=energies,
    )


def _window(request: PlanRequest) -> _Window | PlannerReason:
    """Normalize the prices and lay out the window, or name why there is none.

    Shared by `calculate_plan` and `price_gap` so both agree on which prices a request needs.
    """
    zone = time_zones.require_zone(request.timezone)
    try:
        slots = planning_slots(request.documents, currency=request.currency, timezone=request.timezone)
    except PlannerInputError as err:
        # A missing rate is a data fact and becomes a reason; everything else is bad input.
        if err.code == "missing_fx_rate":
            return "missing_fx_rate"
        raise
    if not slots:
        return "no_published_prices"

    # Two zones: `zone` is the area's own, for calendar and wall-clock questions.
    # `day_zone` is the fixed offset of the day's first published point, used only to
    # find the next quarter-hour boundary (elapsed-time arithmetic). The departure is
    # resolved separately in `zone` by [resolve_departure].
    day_offset = slots[0].start.astimezone(zone).utcoffset() or timedelta(0)
    day_zone = timezone(day_offset)
    now = request.now.astimezone(day_zone)
    floored = now - timedelta(
        minutes=now.minute % STEP_MINUTES, seconds=now.second, microseconds=now.microsecond
    )
    # A `now` exactly on a boundary is usable.
    first_start = floored if floored >= now else floored + timedelta(minutes=STEP_MINUTES)
    horizon = first_start + timedelta(hours=HORIZON_HOURS)

    per_slot = energy_per_slot_kwh(
        request.amps, request.phases, request.voltage_between_phases_v, request.power_cap_kw
    )
    needed = slots_needed(
        request.full_power_kwh, request.amps, request.phases, request.voltage_between_phases_v, request.power_cap_kw
    )
    duration = timedelta(minutes=STEP_MINUTES * needed)

    deadline: datetime | None = None
    if request.departure is not None:
        if request.departure_date is not None:
            deadline = local_instant(request.departure_date, request.departure, zone)
            # A dated departure reaches as far as its deadline, past the 24 hours of a daily one.
            horizon = max(horizon, deadline)
        else:
            deadline = resolve_departure(request.now, request.timezone, request.departure, first_start)
    departure_deadline = deadline
    if request.window_end is not None:
        deadline = request.window_end if deadline is None else min(deadline, request.window_end)
    varied = _varied_window(
        request,
        zone=zone,
        slots=slots,
        first_start=first_start,
        horizon=horizon,
        deadline=deadline,
        departure_deadline=departure_deadline,
        per_slot=per_slot,
    )
    if varied is not None:
        return varied
    short = False

    if deadline is None:
        # No deadline: the window ends exactly at the horizon.
        required_end = horizon
        latest_start_exclusive = horizon - duration + timedelta(minutes=STEP_MINUTES)
        if latest_start_exclusive <= first_start:
            # The request cannot fit in the window at all, whatever the prices say.
            return "insufficient_price_horizon"
    else:
        # Deadline: the bound is the latest start, so the last slot may end at the deadline.
        # Absolute time throughout: the deadline is in the area's zone, and wall-clock arithmetic on
        # it would move the latest start by an hour on a clock-change night. The deadline is first
        # brought down to the last slot boundary at or before it, so no slot starting at or after the
        # departure is ever required (a 00:10 departure needs no price for 00:00 of the next day).
        step = timedelta(minutes=STEP_MINUTES)
        last_end = first_start + step * ((deadline.astimezone(timezone.utc) - first_start) // step)
        latest_start_exclusive = min(horizon, last_end - duration + step)
        if latest_start_exclusive <= first_start:
            if departure_deadline is None or deadline != departure_deadline:
                # A caller's own tighter window (the published part, what must be bought before a
                # publication) is a question about that window: it is refused, never shortened.
                return "deadline_too_short"
            # The need cannot be met by the departure. Best effort, the conservative choice: every whole
            # slot from the first usable one up to the departure, so the car leaves with the most energy
            # there was time for. That is one contiguous run, so the period limit can never cut energy
            # here; were it ever to, delivering the most energy wins over the limit.
            fit = (min(last_end, horizon) - first_start) // step
            if fit < 1:
                # Not one whole slot before the departure: nothing can be planned.
                return "deadline_too_short"
            needed = fit
            duration = step * fit
            latest_start_exclusive = first_start + step
            # Short only where the slots that fit leave a real shortfall, not a part of the last slot.
            short = fit * per_slot < request.full_power_kwh * (1 - NEAR_ENOUGH_PERCENT / 100)
        # Where the latest possible start's run ends: never past the deadline's last slot boundary, so
        # no price at or after the deadline (or a caller's own `window_end`) is ever required.
        required_end = latest_start_exclusive - step + duration
    return _Window(
        slots=slots,
        zone=zone,
        first_start=first_start,
        horizon=horizon,
        deadline=deadline,
        required_end=required_end,
        needed=needed,
        per_slot=per_slot,
        short=short,
    )


@dataclass(frozen=True, slots=True)
class PriceGap:
    """Where a request's window runs out of published prices.

    `known` is the contiguous published slots from the first usable one up to the gap;
    `missing_from` is the first unpublished instant; `deadline` is when the charge must
    finish (departure or 24-hour horizon).
    """

    first_start: datetime
    missing_from: datetime
    deadline: datetime
    known: tuple[PlanningSlot, ...]
    #: The need does not fit before the departure at all (best effort, `_Window.short`).
    short: bool = False


def price_gap(request: PlanRequest) -> PriceGap | None:
    """The gap in a request's published prices, or `None` when it is fully priced.

    Also `None` when the window cannot be laid out (`calculate_plan` reports why).
    """
    request = request.validated()
    window = _window(request)
    if isinstance(window, str):
        return None
    published = {slot.start: slot for slot in window.slots}
    known: list[PlanningSlot] = []
    cursor = window.first_start
    while cursor < window.required_end:
        slot = published.get(cursor)
        if slot is None:
            return PriceGap(
                first_start=window.first_start,
                missing_from=cursor,
                deadline=window.end,
                known=tuple(known),
                short=window.short,
            )
        known.append(slot)
        cursor += timedelta(minutes=STEP_MINUTES)
    return None


def plan_unpriced(request: PlanRequest) -> PlanResult:
    """Charge at once from the first usable slot, at unknown prices.

    Used when prices are unpublished and waiting would miss the deadline (`price_wait`).
    One run of consecutive slots, each flagged unpriced; cost is reported as zero.
    """
    request = request.validated()
    window = _window(request)
    if isinstance(window, str):
        return _no_plan(request, window)
    step = timedelta(minutes=STEP_MINUTES)
    count = 0
    while count < window.needed and window.first_start + step * (count + 1) <= window.end:
        count += 1
    if count == 0:
        return _no_plan(request, "deadline_too_short")
    starts = [window.first_start + step * index for index in range(count)]
    slot_kwh: tuple[float, ...] = ()
    planned_kw = request.planned_kw
    if window.energies is None and request.taper_kwh <= 0:
        delivered = count * window.per_slot
    else:
        slot_kwh = tuple(
            _tapered([window.slot_kwh(start) for start in starts], request, window.per_slot)
        )
        delivered = sum(slot_kwh)
        planned_kw = delivered / (count * SLOT_HOURS)
    return PlanResult(
        version=CONTRACT_VERSION,
        area_id=request.area_id,
        timezone=request.timezone,
        currency=request.currency,
        major_unit=request.major_unit,
        minor_unit=request.minor_unit,
        now=request.now,
        reason=None,
        power_kw=planned_kw,
        requested_kwh=request.requested_kwh,
        delivered_kwh=delivered,
        distance_mil=delivered / request.consumption_kwh_per_10km,
        estimated_cost=0.0,
        periods=((starts[0], starts[-1] + step),),
        slots=tuple(
            SelectedSlot(
                start=start,
                end=start + step,
                local_major_per_kwh=0.0,
                effective_minor_per_kwh=0.0,
                unpriced=True,
                source=UNPRICED_SOURCE,
            )
            for start in starts
        ),
        unpriced_slots=count,
        priced_slots=0,
        unpriced=True,
        slots_needed=count,
        short_of_deadline=window.short,
        slot_kwh=slot_kwh,
        now_cost_at_need=None if not slot_kwh else 0.0,
    )


#: `SelectedSlot.source` of a slot charged without any published price (`plan_unpriced`).
UNPRICED_SOURCE: Final = "unpriced"


def calculate_plan(request: PlanRequest) -> PlanResult:
    """The whole calculation: normalize, choose, and report, or say why not.

    Each step can end with a named reason rather than a partial answer. What to do about
    `insufficient_price_horizon` is `price_wait`'s decision, not this function's.
    """
    request = request.validated()
    window = _window(request)
    if isinstance(window, str):
        return _no_plan(request, window)
    zone = window.zone
    slots = window.slots
    first_start = window.first_start
    horizon = window.horizon
    deadline = window.deadline
    needed = window.needed
    per_slot = window.per_slot

    candidates, refusal = _candidates(slots, first_start=first_start, required_end=window.required_end)
    if refusal is not None:
        return _no_plan(request, refusal)
    by_energy = window.energies is not None and not window.short
    if not by_energy and len(candidates) < needed:
        return _no_plan(request, "insufficient_price_horizon")

    latest_end = deadline if deadline is not None else horizon
    if by_energy:
        found = _choose_by_energy(
            candidates,
            [window.slot_kwh(slot.start) for slot in candidates],
            request.full_power_kwh,
            request.max_periods,
            request.fiscal,
            latest_end,
        )
        if found is _TOO_LARGE:
            # A search this large would take seconds on a small host: the plan as it is without the per-hour caps, and
            # said so (the diagnostics' `per_hour_caps_dropped`).
            return replace(calculate_plan(replace(request, power_cap_kw_by_hour=None)), per_hour_caps_dropped=True)
        chosen = found
    else:
        # A short window takes every slot it has (one run), whatever each delivers.
        chosen = _choose(candidates, needed, per_slot, request.max_periods, request.fiscal, latest_end)
    if chosen is None:
        return _no_plan(request, "insufficient_price_horizon")

    selected = tuple(candidates[index] for index in chosen)
    periods = _periods(selected)
    slot_kwh: tuple[float, ...] = ()
    now_cost_at_need: float | None = None
    planned_kw = request.planned_kw
    if window.energies is None and request.taper_kwh <= 0:
        delivered = needed * per_slot
        cost_minor = sum(
            per_slot * effective_minor_per_kwh(slot.local_major_per_kwh, request.fiscal, slot.start)
            for slot in selected
        )
        # The same number of slots straight from the first usable one: charging now, at the same power.
        now_minor = sum(
            per_slot * effective_minor_per_kwh(slot.local_major_per_kwh, request.fiscal, slot.start)
            for slot in candidates[:needed]
        )
    else:
        slot_kwh = tuple(_tapered([window.slot_kwh(slot.start) for slot in selected], request, per_slot))
        needed = len(selected)
        delivered = sum(slot_kwh)
        planned_kw = delivered / (needed * SLOT_HOURS)
        cost_minor = sum(
            kwh * effective_minor_per_kwh(slot.local_major_per_kwh, request.fiscal, slot.start)
            for slot, kwh in zip(selected, slot_kwh, strict=True)
        )
        now_minor, now_at_need_minor = _now_run_minor(candidates, window, request)
        now_cost_at_need = now_at_need_minor / 100
    return PlanResult(
        version=CONTRACT_VERSION,
        area_id=request.area_id,
        timezone=request.timezone,
        currency=request.currency,
        major_unit=request.major_unit,
        minor_unit=request.minor_unit,
        now=request.now,
        reason=None,
        power_kw=planned_kw,
        requested_kwh=request.requested_kwh,
        delivered_kwh=delivered,
        distance_mil=delivered / request.consumption_kwh_per_10km,
        estimated_cost=cost_minor / 100,
        periods=periods,
        slots=tuple(
            SelectedSlot(
                start=slot.start,
                end=slot.end,
                local_major_per_kwh=slot.local_major_per_kwh,
                effective_minor_per_kwh=effective_minor_per_kwh(slot.local_major_per_kwh, request.fiscal, slot.start),
                unpriced=False,
                source=slot.source,
            )
            for slot in selected
        ),
        unpriced_slots=0,
        priced_slots=needed,
        unpriced=False,
        slots_needed=needed,
        horizon=_horizon(candidates, selected, zone=zone, fiscal=request.fiscal),
        short_of_deadline=window.short,
        now_cost=now_minor / 100,
        slot_kwh=slot_kwh,
        now_cost_at_need=now_cost_at_need,
    )


def _now_run_minor(candidates: list[PlanningSlot], window: _Window, request: PlanRequest) -> tuple[float, float]:
    """With slots that differ (or a taper): what charging from the first usable slot on costs (minor unit) until the
    need is covered (every slot, when it never is), with its whole slots, and stopped at the need."""
    run: list[float] = []
    covered = 0.0
    for slot in candidates:
        run.append(window.slot_kwh(slot.start))
        covered += run[-1]
        if covered >= request.full_power_kwh - _COVER_EPSILON_KWH:
            break
    energies = _tapered(run, request, window.per_slot)
    prices = [
        effective_minor_per_kwh(slot.local_major_per_kwh, request.fiscal, slot.start)
        for slot in candidates[: len(energies)]
    ]
    total = sum(kwh * price for kwh, price in zip(energies, prices, strict=True))
    extra = sum(energies) - request.requested_kwh
    if not energies or extra < -_COVER_EPSILON_KWH:
        return total, total
    return total, total - extra * prices[-1]


#: Less than this left over in the last slot is a need that fills its slots exactly (float noise).
_WHOLE_SLOTS_KWH: Final = 1e-6


def ending_at_need(result: PlanResult) -> PlanResult:
    """A plan whose charge stops once its need is delivered, as a kWh need counted with an energy register does.

    The planner buys whole slots, so the last one would deliver more than the need: the stated energy is the need
    itself, and the cost counts every slot whole but the last one in time, which counts only for the share of it
    the need takes (the same for the cost of charging now, whose last slot is the last of the first ones). The
    slots and periods stay whole (what is installed); `need_met_at` says where in the last one the need is met.
    A plan short of its departure, or one whose slots hold a little less than the need (near enough to count as
    ready, `NEAR_ENOUGH_PERCENT`), is unchanged: every slot runs and the count never ends it early. One with no
    slots, or one whose need fills its slots exactly, is unchanged beyond the flag.
    """
    if not result.has_plan or result.short_of_deadline or not result.slots or result.power_kw <= 0:
        return result
    per_slot = result._last_slot_kw() * SLOT_HOURS
    extra = result.delivered_kwh - result.requested_kwh
    if extra < -_WHOLE_SLOTS_KWH:
        return result
    if extra <= _WHOLE_SLOTS_KWH or extra >= per_slot:
        return replace(result, ends_at_need=True)
    last = max(result.slots, key=lambda slot: slot.start)
    now_cost = result.now_cost
    if result.slot_kwh:
        now_cost = result.now_cost_at_need
    elif now_cost is not None and len(result.horizon) >= result.slots_needed:
        now_cost -= extra * result.horizon[result.slots_needed - 1].effective_minor_per_kwh / 100
    return replace(
        result,
        delivered_kwh=result.requested_kwh,
        distance_mil=result.distance_mil * result.requested_kwh / result.delivered_kwh,
        estimated_cost=result.estimated_cost - extra * last.effective_minor_per_kwh / 100,
        now_cost=now_cost,
        ends_at_need=True,
    )


def _no_plan(request: PlanRequest, reason: PlannerReason) -> PlanResult:
    """A result that carries the reason and no plan, keeping the identity intact."""
    return PlanResult(
        version=CONTRACT_VERSION,
        area_id=request.area_id,
        timezone=request.timezone,
        currency=request.currency,
        major_unit=request.major_unit,
        minor_unit=request.minor_unit,
        now=request.now,
        reason=reason,
        power_kw=request.planned_kw,
        requested_kwh=request.requested_kwh,
        delivered_kwh=0.0,
        distance_mil=0.0,
        estimated_cost=0.0,
        periods=(),
        slots=(),
        unpriced_slots=0,
        priced_slots=0,
        unpriced=False,
        slots_needed=0,
    )


@dataclass(frozen=True, slots=True)
class _State:
    """One state of the search: what it has chosen, and what that has cost."""

    selected: int
    runs: int
    active: bool
    cost: float
    slots: tuple[int, ...]


def _rank(state: _State) -> tuple[float, tuple[int, ...]]:
    """What a state is compared by: lowest cost, then, among equal costs, the latest slots.

    The indices run from the last chosen slot backwards and negated, so a later slot sorts first.
    """
    return state.cost, tuple(-index for index in reversed(state.slots))


def _choose(
    candidates: list[PlanningSlot],
    needed: int,
    per_slot: float,
    period_cap: int | None,
    fiscal: FiscalChoice,
    latest_end_inclusive: datetime | None,
) -> tuple[int, ...] | None:
    """Which slots to charge in: exactly `needed` of them, at most `period_cap` runs, or automatic periods."""
    if period_cap is AUTO_PERIODS:
        return _choose_auto(candidates, needed, per_slot, fiscal, latest_end_inclusive)
    return _choose_capped(candidates, needed, per_slot, period_cap, fiscal, latest_end_inclusive)


def start_cost_minor(candidates: list[PlanningSlot], fiscal: FiscalChoice) -> float:
    """What one start costs under automatic periods, in the area's minor unit (`START_COST_KWH`).

    The mean is of the magnitudes, so a window of negative prices never makes a start pay.
    """
    if not candidates:
        return 0.0
    level = sum(abs(effective_minor_per_kwh(slot.local_major_per_kwh, fiscal, slot.start)) for slot in candidates)
    return START_COST_KWH * level / len(candidates)


@dataclass(frozen=True, slots=True)
class _AutoState:
    """One state of the automatic search: chosen count, the open run's length (capped at the shortest
    run, 0 when no run is open), the runs started and their cost."""

    selected: int
    length: int
    runs: int
    cost: float
    slots: tuple[int, ...]


def _choose_auto(
    candidates: list[PlanningSlot],
    needed: int,
    per_slot: float,
    fiscal: FiscalChoice,
    latest_end_inclusive: datetime | None,
) -> tuple[int, ...] | None:
    """Automatic periods: exactly `needed` slots for the lowest cost plus `start_cost_minor` per run, every
    run at least `SHORTEST_BLOCK_SLOTS` long (or the whole need, when that is smaller).

    The same dynamic program as `_choose_capped` without a cap on the runs, so the state is the chosen count
    and the open run's length. One contiguous run is always a candidate, so this finds a plan whenever a
    cap of one would. Ties: the objective is compared to a millionth of the minor unit (sums of the same
    prices in another order differ in the last bit), then the latest slots win, as for a number.
    """
    shortest = min(SHORTEST_BLOCK_SLOTS, needed)
    start_cost = start_cost_minor(candidates, fiscal)

    def rank(state: _AutoState) -> tuple[float, tuple[int, ...]]:
        return round(state.cost + start_cost * state.runs, 6), tuple(-index for index in reversed(state.slots))

    states: dict[tuple[int, int], _AutoState] = {(0, 0): _AutoState(0, 0, 0, 0.0, ())}
    for index, slot in enumerate(candidates):
        next_states: dict[tuple[int, int], _AutoState] = {}
        slot_cost = per_slot * effective_minor_per_kwh(slot.local_major_per_kwh, fiscal, slot.start)

        def keep(state: _AutoState) -> None:
            key = (state.selected, state.length)
            existing = next_states.get(key)  # noqa: B023 - only called within this iteration
            if existing is None or rank(state) < rank(existing):
                next_states[key] = state  # noqa: B023

        ends_inside_the_window = latest_end_inclusive is None or slot.end <= latest_end_inclusive
        for state in states.values():
            if state.length == 0 or state.length >= shortest:
                # A run may end only once it is long enough.
                keep(_AutoState(state.selected, 0, state.runs, state.cost, state.slots))
            if ends_inside_the_window and state.selected < needed:
                keep(
                    _AutoState(
                        selected=state.selected + 1,
                        length=min(state.length + 1, shortest),
                        runs=state.runs + (1 if state.length == 0 else 0),
                        cost=state.cost + slot_cost,
                        slots=state.slots + (index,),
                    )
                )
        states = next_states

    best: _AutoState | None = None
    for state in states.values():
        if state.selected != needed or 0 < state.length < shortest:
            continue
        if best is None or rank(state) < rank(best):
            best = state
    return None if best is None else best.slots


def _choose_capped(
    candidates: list[PlanningSlot],
    needed: int,
    per_slot: float,
    period_cap: int,
    fiscal: FiscalChoice,
    latest_end_inclusive: datetime | None,
) -> tuple[int, ...] | None:
    """Which slots to charge in: exactly `needed` of them, for the lowest total cost.

    A dynamic program with state (chosen count, runs, previous slot chosen) and transitions
    skip / start a run / continue a run, so plans may be non-contiguous and the period cap
    binds properly (a greedy merge is not equivalent). [latest_end_inclusive] bounds the end
    of any chosen slot; `None` means unbounded. Ties: states compare by `(cost, latest-first)` over
    chronological candidates, so equal costs pick the latest slots (the car sits plugged in, charges
    last and leaves with the freshest charge); no epsilon.
    """
    initial = _State(selected=0, runs=0, active=False, cost=0.0, slots=())
    states: dict[tuple[int, int, bool], _State] = {(0, 0, False): initial}

    for index, slot in enumerate(candidates):
        next_states: dict[tuple[int, int, bool], _State] = {}
        slot_cost = per_slot * effective_minor_per_kwh(slot.local_major_per_kwh, fiscal, slot.start)

        def keep(state: _State) -> None:
            key = (state.selected, state.runs, state.active)
            existing = next_states.get(key)  # noqa: B023 - only called within this iteration
            if existing is None or _rank(state) < _rank(existing):
                next_states[key] = state  # noqa: B023

        for state in states.values():
            # Skipping is always allowed and ends a run.
            keep(_State(state.selected, state.runs, False, state.cost, state.slots))
            runs = state.runs + (0 if state.active else 1)
            ends_inside_the_window = latest_end_inclusive is None or slot.end <= latest_end_inclusive
            if ends_inside_the_window and state.selected < needed and runs <= period_cap:
                keep(
                    _State(
                        selected=state.selected + 1,
                        runs=runs,
                        active=True,
                        cost=state.cost + slot_cost,
                        slots=state.slots + (index,),
                    )
                )
        states = next_states

    best: _State | None = None
    for state in states.values():
        if state.selected != needed:
            continue
        if best is None or _rank(state) < _rank(best):
            best = state
    return None if best is None else best.slots


#: The energy search's resolution: states whose energy differs by less than the smallest slot's share of this many
#: parts are one state (the cheaper is kept), so it may now and then buy one slot more than an exact search would.
ENERGY_STEPS_PER_SLOT: Final = 4
#: Above this many states over all candidates the energy search is not run (about half a second on a desktop, run in
#: the executor by `auto_controller`): the plan is then made without the per-hour caps, as before them.
ENERGY_SEARCH_LIMIT: Final = 400_000

#: A per-hour cap at or below this (kW) pauses the hour (`PlanRequest.power_cap_kw_by_hour` takes no zero): its slots
#: deliver nothing and the energy search never charges in them, so they neither count toward the need nor shrink the
#: search's resolution to nothing (which would set the caps aside as too large a search).
PAUSED_CAP_KW: Final = 0.05

#: `_choose_by_energy`'s answer when the search would be too large.
_TOO_LARGE: Final = (-1,)


def _choose_by_energy(
    candidates: list[PlanningSlot],
    energies: list[float],
    need_kwh: float,
    period_cap: int | None,
    fiscal: FiscalChoice,
    latest_end_inclusive: datetime | None,
) -> tuple[int, ...] | None:
    """Which slots to charge in when they deliver different energy (`energies`, per candidate): the lowest cost
    (each slot's energy at its price, plus `start_cost_minor` per run under automatic periods) whose slots together
    cover `need_kwh`, in at most `period_cap` runs or, with automatic periods, every run at least
    `SHORTEST_BLOCK_SLOTS` long (one slot when a single slot can cover the need).

    The same dynamic program as `_choose_capped` and `_choose_auto`, with the energy covered so far in place of the
    count chosen: a slot is added only while the need is not covered, so the last slot is the one that covers it
    (as the count's last one does), and cheapest-by-price stays the rule since a slot's cost is its energy at its
    price. The energy is kept exactly; states are merged by energy in steps of a `ENERGY_STEPS_PER_SLOT`th of the
    smallest slot. Ties as there: the objective (to a millionth of the minor unit under automatic periods), then the
    latest slots.
    `_TOO_LARGE` when the search would exceed `ENERGY_SEARCH_LIMIT`.
    """
    auto = period_cap is AUTO_PERIODS
    target = need_kwh - _COVER_EPSILON_KWH
    charging = [kwh for kwh in energies if kwh > 0]
    if not charging:
        return None
    # A paused slot (no energy, `PAUSED_CAP_KW`) is never charged in: the resolution is the smallest slot that charges.
    unit = min(charging) / ENERGY_STEPS_PER_SLOT
    full = max(1, math.ceil(round(need_kwh / unit, _SLOT_DIGITS)))
    shortest = 1 if max(energies) >= target else SHORTEST_BLOCK_SLOTS
    width = shortest + 1 if auto else (_as_int(period_cap) + 1) * 2
    if (full + 1) * width * len(candidates) > ENERGY_SEARCH_LIMIT:
        return _TOO_LARGE
    start_cost = start_cost_minor(candidates, fiscal) if auto else 0.0
    longest = shortest if auto else 1

    def bucket(energy: float) -> int:
        return full if energy >= target else min(int(energy / unit), full - 1)

    # key -> (rank, energy, runs, length, cost); the rank's second part is the chosen slots, latest first, as a
    # linked tuple `(-index, earlier)`: compared as `_rank` compares its reversed tuple.
    State = tuple[tuple[float, tuple[Any, ...]], float, int, int, float]
    states: dict[tuple[int, ...], State] = {(0, 0, 0): ((0.0, ()), 0.0, 0, 0, 0.0)}
    for index, slot in enumerate(candidates):
        kwh = energies[index]
        price = effective_minor_per_kwh(slot.local_major_per_kwh, fiscal, slot.start)
        ends_inside_the_window = latest_end_inclusive is None or slot.end <= latest_end_inclusive
        next_states: dict[tuple[int, ...], State] = {}

        def keep(energy: float, runs: int, length: int, cost: float, path: tuple[Any, ...]) -> None:
            # As the count searches: to a millionth under automatic periods, exactly under a number.
            rank = (round(cost + start_cost * runs, 6) if auto else cost, path)
            key = (bucket(energy), length) if auto else (bucket(energy), runs, length)
            existing = next_states.get(key)  # noqa: B023 - only called within this iteration
            if existing is None or rank < existing[0]:
                next_states[key] = (rank, energy, runs, length, cost)  # noqa: B023

        for (_rank_cost, path), energy, runs, length, cost in states.values():
            if not auto or length == 0 or length >= shortest:
                # Skipping ends a run; under automatic periods only once it is long enough.
                keep(energy, runs, 0, cost, path)
            if not ends_inside_the_window or energy >= target or kwh <= 0:
                continue
            new_runs = runs + (1 if length == 0 else 0)
            if not auto and new_runs > _as_int(period_cap):
                continue
            keep(energy + kwh, new_runs, min(length + 1, longest), cost + kwh * price, (-index, path))
        states = next_states

    best: State | None = None
    for state in states.values():
        _rank_pair, energy, _runs, length, _cost = state
        if energy < target or (auto and 0 < length < shortest):
            continue
        if best is None or state[0] < best[0]:
            best = state
    if best is None:
        return None
    chosen: list[int] = []
    path = best[0][1]
    while path:
        chosen.append(-path[0])
        path = path[1]
    return tuple(reversed(chosen))


def cheapest_slots(
    candidates: list[PlanningSlot],
    needed: int,
    per_slot: float,
    period_cap: int | None,
    fiscal: FiscalChoice,
    latest_end_inclusive: datetime | None,
) -> tuple[PlanningSlot, ...] | None:
    """The cheapest `needed` of these slots in at most `period_cap` runs (or automatic periods, `None`), or
    `None` when none fit.

    The planner's own search over candidates the caller supplies, for readers that must price a
    hypothetical window the same way a real one is priced (see `planning/history_wait.py`).
    """
    chosen = _choose(candidates, needed, per_slot, period_cap, fiscal, latest_end_inclusive)
    return None if chosen is None else tuple(candidates[index] for index in chosen)


def _periods(selected: tuple[PlanningSlot, ...]) -> tuple[tuple[datetime, datetime], ...]:
    """Contiguous chosen slots merged into half-open `[start, end)` periods.

    Merging is by instant, not local clock label, so clock changes neither join nor split runs.
    """
    periods: list[list[datetime]] = []
    for slot in selected:
        if periods and periods[-1][1] == slot.start:
            periods[-1][1] = slot.end
        else:
            periods.append([slot.start, slot.end])
    return tuple((start, end) for start, end in periods)


@dataclass(frozen=True, slots=True)
class TargetEnergyRequest:
    """What a target state of charge needs, with every source made explicit.

    `capacity_kwh` is resolved by the caller; `None` means unknown, never zero.
    `apply_default_target` is a request, not a default.
    """

    soc_percent: float
    capacity_kwh: float | None
    stored_target_percent: int | None = None
    vehicle_max_percent: float | None = None
    apply_default_target: bool = False
    whole_kwh_input: bool = False


def _target_or_none(request: TargetEnergyRequest) -> int | None:
    """The effective target when it can be worked out, else `None`.

    Used on the unknown-capacity path, where an unresolvable target must not turn the answer into an exception.
    """
    try:
        return effective_target_soc_percent(
            request.stored_target_percent,
            request.vehicle_max_percent,
            apply_default_target=request.apply_default_target,
        )
    except PlannerInputError:
        return None


@dataclass(frozen=True, slots=True)
class TargetEnergyResolution:
    """The energy a target implies: a number, a reason, or both, but never a guess."""

    reason: TargetEnergyReason
    kwh: float | None
    target_percent: int | None
    effective_capacity_kwh: float | None

def effective_target_soc_percent(
    stored_target_percent: int | None,
    vehicle_max_percent: float | None,
    *,
    apply_default_target: bool,
) -> int:
    """The target to work with: the stored one, else the asked-for default, capped.

    A stored value above the vehicle's own limit is clamped here, not rewritten in
    storage, so the choice survives pointing the settings at another car. A vehicle
    with no usable maximum caps nothing.
    """
    ceiling = 100
    if vehicle_max_percent is not None:
        maximum = _finite(vehicle_max_percent, "invalid_target_soc", "vehicle_max_percent")
        ceiling = min(100, max(0, math.floor(maximum)))
    if stored_target_percent is None:
        if not apply_default_target:
            _refuse(
                "invalid_target_soc",
                "no stored target was given and the Android-compatible default was not requested",
            )
        chosen = DEFAULT_TARGET_SOC_PERCENT
    else:
        chosen = _as_int(stored_target_percent)
        if not 0 <= chosen <= 100:
            _refuse("invalid_target_soc", "the stored target must be a percentage")
    return min(chosen, ceiling)


def resolve_target_energy(request: TargetEnergyRequest) -> TargetEnergyResolution:
    """How much energy a target state of charge needs, or why that cannot be said.

    * `unknown_capacity`: `kwh` is `None`, not zero.
    * `already_at_target`: `kwh` is `0.0` and must not become a plan.
    * `ok`: a positive figure; with `whole_kwh_input` rounded up into the 1..100 kWh slider range.
    """
    soc = _finite(request.soc_percent, "invalid_target_soc", "soc_percent")
    # Capacity first: an unknown battery size is a more useful answer than a target complaint.
    capacity = request.capacity_kwh
    usable: float | None = None
    if capacity is not None:
        candidate = _finite(capacity, "invalid_target_soc", "capacity_kwh")
        usable = candidate if candidate > 0 else None
    if usable is None:
        return TargetEnergyResolution(
            "unknown_capacity",
            None,
            _target_or_none(request),
            None,
        )

    target = effective_target_soc_percent(
        request.stored_target_percent,
        request.vehicle_max_percent,
        apply_default_target=request.apply_default_target,
    )

    needed = max(0.0, (target - soc) / 100.0 * usable)
    if needed == 0.0:
        return TargetEnergyResolution("already_at_target", 0.0, target, usable)
    if request.whole_kwh_input:
        needed = float(min(ENERGY_SLIDER_MAX_KWH, max(ENERGY_SLIDER_MIN_KWH, math.ceil(needed))))
    return TargetEnergyResolution("ok", needed, target, usable)


@dataclass(frozen=True, slots=True)
class ChartInterval:
    """One row a chart can draw: a published price, with the two figures beside it.

    `raw_minor_per_kwh` is the converted relay price; `effective_minor_per_kwh` adds the fiscal choice.
    """

    start: datetime
    end: datetime
    utc_start: datetime
    utc_end: datetime
    day: date
    raw_minor_per_kwh: float
    effective_minor_per_kwh: float


def document_rate(document: PriceDocument, currency: str) -> float:
    """The day's own rate for the area's currency, for readers that show a price.

    The same call as `_rate_for`, so the rule has one implementation.
    """
    return _rate_for(document, currency)


def chart_intervals(
    documents: tuple[PriceDocument, ...],
    *,
    currency: str,
    fiscal: FiscalChoice,
) -> tuple[ChartInterval, ...]:
    """Every published interval of these documents, ready to draw, in instant order.

    Rows are the relay's own resolution (including 23- and 25-hour days), never
    re-gridded, and nothing is invented. Two documents pricing the same instant give
    one row, the caller's order winning, as in `planning_slots`.
    """
    rows: dict[datetime, ChartInterval] = {}
    for document in (piece for whole in documents for piece in whole.pieces()):
        rate = document_rate(document, currency)
        for interval in document.intervals:
            if interval.utc_start in rows:
                continue
            local_major = interval.eur_per_kwh * rate
            rows[interval.utc_start] = ChartInterval(
                start=interval.start,
                end=interval.end,
                utc_start=interval.utc_start,
                utc_end=interval.utc_end,
                day=document.day,
                raw_minor_per_kwh=local_major * 100,
                effective_minor_per_kwh=effective_minor_per_kwh(local_major, fiscal, interval.utc_start),
            )
    return tuple(rows[start] for start in sorted(rows))
