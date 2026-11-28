"""Auto settings: what a person chose, stored once for the whole installation.

One HA `Store` document keyed by charger config-entry id, holding a frozen typed
record per charger. It validates, stores and hands out settings; nothing here calculates.

* The store owns intent, not live state: `target_soc` stores which vehicle and what
  target; the live reading and capacity arrive with the proposal calculation.
* Fiscal values have three states: off, on with an explicit override, or on using the
  area catalogue's suggestion. `None` is not zero.
* Overrides live per area inside the charger's record, so switching SE4 to FI never
  applies Swedish öre values in Finland, and switching back finds the SE4 choice.
* Stored JSON is untrusted: every record is read in exactly the shape `as_dict` writes
  (all keys, none unknown, no coercion) and refused by name otherwise.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from typing import Any, Callable, Final, Literal

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..execution.catch_up import CatchUp
from ..execution.power_energy import configured_register_entity
from ..notifications.settings import NotificationSettings, NotificationSettingsError
from .planner import high_load_window_problem, HighLoadWindow, MAX_PERIODS, MIN_PERIODS
from ..pricing.tariff_schedule import TariffSchedule, TariffScheduleError
from ..runtime import domain_data
from ..vehicles.camera_settings import CameraSettings, CameraSettingsError


_LOGGER = logging.getLogger(__name__)

#: Stored document schema, also HA's storage envelope version.
STORAGE_VERSION: Final = 1

STORAGE_KEY: Final = f"{DOMAIN}_auto_settings"
#: Schemas this release reads and writes.
SUPPORTED_SCHEMAS: Final = (1,)
EnergyDriver = Literal["manual_kwh", "target_soc"]

#: What a person may mean by "stop for now"; resolved to an instant (or none) at admission.
PauseChoice = Literal["next_period", "until_tomorrow", "until_resumed", "manual"]
PAUSE_NEXT_PERIOD: Final = "next_period"
PAUSE_UNTIL_TOMORROW: Final = "until_tomorrow"
PAUSE_UNTIL_RESUMED: Final = "until_resumed"
#: The pause choices a person picks (`pause` requests, `pause_choices`).
PAUSE_CHOICES: Final = (PAUSE_NEXT_PERIOD, PAUSE_UNTIL_TOMORROW, PAUSE_UNTIL_RESUMED)
#: A person's Start or Stop: Auto is paused for the plug-in session. Never picked as a choice; the
#: Start or the Stop itself admits it (`AutoExecutor`), and it ends with the session.
PAUSE_MANUAL: Final = "manual"
#: Every choice a stored pause may carry.
STORED_PAUSE_CHOICES: Final = (*PAUSE_CHOICES, PAUSE_MANUAL)
#: What the person did that paused Auto (`PauseIntent.action`).
MANUAL_START: Final = "start"
MANUAL_STOP: Final = "stop"
MANUAL_ACTIONS: Final = (MANUAL_START, MANUAL_STOP)
#: Which plug-in session a manual pause belongs to (`PauseIntent.scope`): the one the car is in now (it
#: ends at the unplug), or, for a Stop given with no car plugged in, the next one (it ends at the unplug
#: after the next plug-in).
MANUAL_SCOPE_PLUG_IN: Final = "plug_in"
MANUAL_SCOPE_NEXT_PLUG_IN: Final = "next_plug_in"
MANUAL_SCOPES: Final = (MANUAL_SCOPE_PLUG_IN, MANUAL_SCOPE_NEXT_PLUG_IN)

DRIVER_MANUAL_KWH: Final = "manual_kwh"
DRIVER_TARGET_SOC: Final = "target_soc"

#: Charging strategy: `cheapest` (price planner), `solar` (surplus only) or `hybrid`
#: (cheapest, holding back grid energy for forecast sun).
STRATEGY_CHEAPEST: Final = "cheapest"
STRATEGY_SOLAR: Final = "solar"
STRATEGY_HYBRID: Final = "hybrid"
STORED_STRATEGIES: Final = (STRATEGY_CHEAPEST, STRATEGY_SOLAR, STRATEGY_HYBRID)

#: Visible defaults for values that are not safety-sensitive. Phases, current, area,
#: vehicle, capacity and fiscal figures have none: they are `None` or off.
DEFAULT_REQUESTED_KWH: Final = 20.0
DEFAULT_CONSUMPTION_KWH_PER_10KM: Final = 2.0
#: Automatic charge periods (`planning/planner.py` `AUTO_PERIODS`): no cap, a start cost per period instead.
DEFAULT_MAX_PERIODS: Final = None
#: The numbers a person may set in place of automatic periods (`MIN_PERIODS` and `MAX_PERIODS`, from the planner).
DEFAULT_DEPARTURE: Final = time(8, 0)

#: How a charger with more than one vehicle finds out which one is plugged in (`vehicles/identification.py`):
#: from the cars' own reports and then by asking, only by asking, or not at all.
IDENTIFY_AUTOMATIC: Final = "automatic"
IDENTIFY_ASK: Final = "ask"
IDENTIFY_OFF: Final = "off"
IDENTIFY_MODES: Final = (IDENTIFY_AUTOMATIC, IDENTIFY_ASK, IDENTIFY_OFF)
#: What the site's import target does when this plan cannot be ready by its departure under it
#: (`site/site_capacity_controller/`): `ask` (hold, and offer "Release the import target for this charge" once), `release` (the departure wins
#: by itself) or `hold` (the target holds, and the status says what is missing).
IF_NOT_READY_ASK: Final = "ask"
IF_NOT_READY_RELEASE: Final = "release"
IF_NOT_READY_HOLD: Final = "hold"
IF_NOT_READY_CHOICES: Final = (IF_NOT_READY_ASK, IF_NOT_READY_RELEASE, IF_NOT_READY_HOLD)

SettingsCode = Literal[
    "invalid_driver",
    "invalid_area",
    "invalid_phases",
    "invalid_amps",
    "invalid_energy",
    "invalid_periods",
    "invalid_departure",
    "invalid_fiscal",
    "invalid_target",
    "invalid_number",
    "unknown_field",
    "missing_field",
    "invalid_proposal",
    "invalid_pause",
    "invalid_strategy",
    "revision_conflict",
    "invalid_energy_baseline",
    "invalid_notifications",
    "invalid_vehicles",
    "invalid_camera",
    "invalid_permission",
]


class AutoSettingsError(ValueError):
    """A settings value that cannot be stored as it stands.

    [code] is the program-facing fact; the message is for the log. Nothing here clamps.
    """

    def __init__(self, code: SettingsCode, message: str) -> None:
        super().__init__(message)
        self.code: SettingsCode = code


def _refuse(code: SettingsCode, message: str) -> None:
    raise AutoSettingsError(code, message)


def _exact_shape(
    raw: Any,
    expected: frozenset[str],
    code: SettingsCode,
    what: str,
    *,
    optional: frozenset[str] = frozenset(),
    later_fields: bool = False,
) -> dict[str, Any]:
    """A stored record carrying exactly these keys, or a refusal naming the wrong shape.

    `as_dict` is the only writer and emits every key, so a missing or unknown key means
    the record is not this schema's. Which keys are required is defined by `as_dict` itself;
    `optional` names the keys a later release added, which `as_dict` writes only when set.

    `later_fields`: a key named in neither is a later release's (3.0's), read past rather than refused. Only for a
    record that keeps such keys and writes them back unchanged (`later_release_fields`): the charger's settings
    record. A nested record stays exact, since a later release may mean something else by a key beside its values.
    """
    if not isinstance(raw, dict):
        _refuse(code, f"{what} must be a stored object")
    missing = expected - set(raw)
    if missing:
        # Counted, not listed: a log line about stored data must not quote it.
        _refuse("missing_field", f"{what} is missing {len(missing)} field(s) of its shape")
    unknown = set(raw) - expected - optional
    if unknown and not later_fields:
        _refuse("unknown_field", f"{what} has {len(unknown)} field(s) this release does not know")
    return raw


def later_release_fields(
    stored: dict[str, Any], expected: frozenset[str], optional: frozenset[str] = frozenset()
) -> tuple[tuple[str, Any], ...]:
    """The keys of a stored record (`_exact_shape`) this release does not know, as they were: a later release's."""
    return tuple(
        (key, value) for key, value in stored.items() if key not in expected and key not in optional
    )


def _finite(value: Any, code: SettingsCode, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _refuse(code, f"{what} must be a number")
    number = float(value)
    if not math.isfinite(number):
        _refuse(code, f"{what} must be finite")
    return number


#: States and reasons a stored proposal may carry; it is only written for a calculated plan
#: (see `auto_controller.AutoState`).
PROPOSAL_STATES: Final = ("proposal_ready", "proposal_unpriced")
PROPOSAL_REASONS: Final = (
    "ready",
    "unpriced",
    # Price-wait outcomes: energy bought before publication, and charging without prices.
    "buying_before_publication",
    "charging_without_prices",
)
#: Which stored reasons each unpriced flag admits.
_PROPOSAL_REASONS_BY_FLAG: Final = {
    False: ("ready", "buying_before_publication"),
    True: ("unpriced", "charging_without_prices"),
}


def _stored_count(value: Any, what: str) -> int:
    """A stored whole number: not a boolean, not a string, not a negative."""
    if isinstance(value, bool) or not isinstance(value, int):
        _refuse("invalid_proposal", f"a stored proposal's {what} must be a whole number")
    if value < 0:
        _refuse("invalid_proposal", f"a stored proposal's {what} must not be negative")
    return value


def _stored_number(value: Any, what: str, *, minimum: float | None = None) -> float:
    """A stored number: not a boolean, not a string, finite, and inside any stated floor."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _refuse("invalid_proposal", f"a stored proposal's {what} must be a number")
    number = float(value)
    if not math.isfinite(number):
        _refuse("invalid_proposal", f"a stored proposal's {what} must be finite")
    if minimum is not None and number < minimum:
        _refuse("invalid_proposal", f"a stored proposal's {what} must not be below {minimum}")
    return number


def _stored_instants(values: Any, what: str) -> tuple[datetime, ...]:
    """A stored list of aware ISO instants, or a refusal."""
    if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
        _refuse("invalid_proposal", f"a stored proposal's {what} must be a list of timestamps")
    parsed: list[datetime] = []
    for item in values:
        moment = dt_util.parse_datetime(item)
        if moment is None or moment.tzinfo is None:
            _refuse("invalid_proposal", f"a stored proposal's {what} must be aware timestamps")
        parsed.append(moment)
    return tuple(parsed)


def _positive(value: Any, code: SettingsCode, what: str) -> float:
    number = _finite(value, code, what)
    if number <= 0:
        _refuse(code, f"{what} must be positive")
    return number


@dataclass(frozen=True, slots=True)
class FiscalOverride:
    """One cost component: off, or on with an explicit value, or on with none.

    `enabled=True, value=None` means "use the area catalogue's suggestion"; it must not
    be stored as zero, because zero is a figure somebody typed.
    """

    enabled: bool = False
    value: float | None = None

    def validated(self, what: str, *, signed: bool = False) -> FiscalOverride:
        """The same component with a usable figure, or a refusal. Only a `signed` one (what a sold kWh earns beyond
        spot, which may be a deduction) takes a negative figure."""
        if not isinstance(self.enabled, bool):
            _refuse("invalid_fiscal", f"{what}.enabled must be a boolean")
        if self.value is None:
            return self
        number = _finite(self.value, "invalid_fiscal", f"{what}.value")
        if number < 0 and not signed:
            _refuse("invalid_fiscal", f"{what}.value must not be negative")
        return FiscalOverride(enabled=self.enabled, value=number)

    def as_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "value": self.value}

    @classmethod
    def from_stored(cls, raw: Any, what: str, *, signed: bool = False) -> FiscalOverride:
        """This component as stored, or a refusal, never a coerced boolean.

        `bool("false")` is `True`, and "on" makes a fee part of a price somebody is charged.
        """
        stored = _exact_shape(raw, frozenset({"enabled", "value"}), "invalid_fiscal", what)
        enabled = stored["enabled"]
        if not isinstance(enabled, bool):
            _refuse("invalid_fiscal", f"{what}.enabled must be a stored boolean")
        return cls(enabled=enabled, value=stored["value"]).validated(what, signed=signed)


#: An electricity price entry's grid tariff keys beside its three fees (`pricing/price_source.py`).
GRID_TARIFF_FEES: Final = ("transfer_percent", "transfer_high")
#: The supplier's markup on each bought kWh (the area's minor unit per kWh, before VAT), stored beside the grid tariff.
SUPPLIER_MARKUP: Final = "supplier_markup"
#: What a sold kWh earns beyond the spot price (the area's minor unit per kWh, as paid out: no VAT, may be negative).
SELL_ADJUSTMENT: Final = "sell_adjustment"
#: A fixed price for each sold kWh (a feed-in tariff; the area's minor unit per kWh, as paid out: no VAT), in place of
#: the spot price and `sell_adjustment`.
SELL_FIXED: Final = "sell_fixed"
#: The two supplier figures, in the order they are stored and sent.
SUPPLIER_FEES: Final = (SUPPLIER_MARKUP, SELL_ADJUSTMENT)
#: The grid fee by time band (`pricing/tariff_schedule.py`), a list of bands beside the grid tariff; `null` for none.
FEE_BANDS: Final = "fee_bands"
HIGH_LOAD_WINDOW: Final = "high_load_window"
HIGH_LOAD_WINDOW_KEYS: Final = ("days", "from_month", "to_month", "from_hour", "to_hour")


def high_load_window_from(raw: Any, what: str = "high_load_window") -> HighLoadWindow:
    """A stored or sent high-load window (exactly its five fields), or `invalid_fiscal`. Never coerced."""
    if not isinstance(raw, dict):
        _refuse("invalid_fiscal", f"{what} must be an object")
    if set(raw) != set(HIGH_LOAD_WINDOW_KEYS):
        _refuse("invalid_fiscal", f"{what} must carry exactly {sorted(HIGH_LOAD_WINDOW_KEYS)}")
    problem = high_load_window_problem(*(raw[key] for key in HIGH_LOAD_WINDOW_KEYS))
    if problem is not None:
        _refuse("invalid_fiscal", f"{what}: {problem}")
    return HighLoadWindow(**{key: raw[key] for key in HIGH_LOAD_WINDOW_KEYS})


def high_load_window_dict(window: HighLoadWindow) -> dict[str, Any]:
    return {key: getattr(window, key) for key in HIGH_LOAD_WINDOW_KEYS}


#: An electricity price entry's demand-charge components (`DemandComponent`), a list beside the grid tariff.
DEMAND_COMPONENTS: Final = "demand_components"
#: How many components a demand charge may have: a day and a night peak, or an all-hours one stacked on a window.
MAX_DEMAND_COMPONENTS: Final = 3
#: The month's peaks a component's charge is the mean of, each on a different day.
DEMAND_TOP_N: Final = (1, 3, 5)
DEMAND_COMPONENT_KEYS: Final = frozenset({"window", "top_n", "price_per_kw"})
DEMAND_PRICE_KEYS: Final = frozenset({"winter", "summer"})
#: A component's optional `peak` (`DemandComponent.period_min` and its billing rules), written only when it differs
#: from the hourly peak billed as measured: a component without it reads exactly as before.
DEMAND_PEAK: Final = "peak"
DEMAND_PEAK_KEYS: Final = frozenset({"period_min", "min_kw", "step_kw", "step_factor"})
#: The periods a peak may be measured over (minutes): the clock hour, or the quarter hour (Austria from 2027/2028).
PEAK_PERIODS: Final = (60, 15)
#: The highest minimum or step accepted (kW), as the power level's.
MAX_PEAK_KW: Final = 1000.0
#: The highest step factor accepted (the price above the step is at most this many times the price below it).
MAX_STEP_FACTOR: Final = 10.0


@dataclass(frozen=True, slots=True)
class DemandComponent:
    """One part of a demand charge (effektavgift): the mean of the month's `top_n` highest hourly means of net
    import, each on a different day, counted in all hours (`window` is `None`) or only inside its own window (the
    shape of the high-load window, wrapping over midnight with the night belonging to the day it starts on).

    `price_winter`/`price_summer` are what the grid operator charges per kW of that mean, in the area's major unit
    (winter is November to March). Either may be unknown (`None`): nothing prices with them yet, they are shown.

    The peak's rules, part of the grid company's tariff (data, no setting of their own; the `peak` key):
    `period_min` is the period a peak is measured over, the clock hour (60) or the quarter hour (15: each hour's
    highest quarter-hour mean, `demand_charge.HourMean.quarter_kw`); `min_kw` the least billed (an Austrian bill is
    at least 2 kW); `step_kw` where the price rises to `step_factor` times itself for the part above (Austria: 1.5
    above 10 kW; `None` for no step). An Austrian part, once its network area's price splits at 10 kW (by 30 June 2028
    at the latest), is `top_n` 1 (the month's single highest quarter hour), no window, a quarter-hour period,
    `min_kw` 2, `step_kw` 10, `step_factor` 1.5; before that (from 1 January 2027) one uniform price, no minimum and
    no step (`planning/demand_presets.py`). The factor 1.5 is E-Control's draft tariff regulation (SNE-T-V 2027,
    every network area's two prices); the principles regulation (BGBl. II Nr. 299/2026 §6(2)) sets two prices but no
    factor, and press reports of a doubled price (2) do not match the draft. Checked 2026-11-28; recheck once the
    tariff regulation is final.
    """

    top_n: int = 1
    window: HighLoadWindow | None = None
    price_winter: float | None = None
    price_summer: float | None = None
    period_min: int = 60
    min_kw: float = 0.0
    step_kw: float | None = None
    step_factor: float = 1.0

    @property
    def quarter(self) -> bool:
        """Whether the peak is a quarter hour's mean."""
        return self.period_min == 15

    @property
    def plain_peak(self) -> bool:
        """The hourly peak billed as measured: no `peak` key is written."""
        return self.period_min == 60 and self.min_kw == 0 and self.step_kw is None and self.step_factor == 1.0

    def billed(self, peak_kw: float, price: float) -> float:
        """What a billed peak (the mean of the top N) of `peak_kw` costs at `price` per kW: never below `min_kw`, the
        part above `step_kw` at `step_factor` times the price."""
        kw = max(peak_kw, self.min_kw)
        if self.step_kw is None or kw <= self.step_kw:
            return price * kw
        return price * (self.step_kw + self.step_factor * (kw - self.step_kw))

    def price_factor_at(self, peak_kw: float) -> float:
        """What a kW more of the billed peak costs at `peak_kw`, as a share of the price: 0 below `min_kw` (already
        billed), `step_factor` at or above `step_kw`, else 1."""
        if peak_kw < self.min_kw:
            return 0.0
        if self.step_kw is not None and peak_kw >= self.step_kw:
            return self.step_factor
        return 1.0

    def validated(self, what: str = "demand component") -> DemandComponent:
        if isinstance(self.top_n, bool) or self.top_n not in DEMAND_TOP_N:
            _refuse("invalid_fiscal", f"{what}.top_n must be one of {list(DEMAND_TOP_N)}")
        window = self.window
        if window is not None:
            window = high_load_window_from(high_load_window_dict(window), f"{what}.window")
        prices: list[float | None] = []
        for season, value in (("winter", self.price_winter), ("summer", self.price_summer)):
            if value is None:
                prices.append(None)
                continue
            number = _finite(value, "invalid_fiscal", f"{what}.price_per_kw.{season}")
            if number < 0:
                _refuse("invalid_fiscal", f"{what}.price_per_kw.{season} must not be negative")
            prices.append(number)
        if isinstance(self.period_min, bool) or self.period_min not in PEAK_PERIODS:
            _refuse("invalid_fiscal", f"{what}.peak.period_min must be one of {list(PEAK_PERIODS)}")
        min_kw = _finite(self.min_kw, "invalid_fiscal", f"{what}.peak.min_kw")
        if not 0 <= min_kw <= MAX_PEAK_KW:
            _refuse("invalid_fiscal", f"{what}.peak.min_kw must be at least 0 and at most {MAX_PEAK_KW:g}")
        step_kw = None
        if self.step_kw is not None:
            step_kw = _finite(self.step_kw, "invalid_fiscal", f"{what}.peak.step_kw")
            if not 0 < step_kw <= MAX_PEAK_KW:
                _refuse("invalid_fiscal", f"{what}.peak.step_kw must be above 0 and at most {MAX_PEAK_KW:g}")
        factor = _finite(self.step_factor, "invalid_fiscal", f"{what}.peak.step_factor")
        if not 1 <= factor <= MAX_STEP_FACTOR:
            _refuse("invalid_fiscal", f"{what}.peak.step_factor must be at least 1 and at most {MAX_STEP_FACTOR:g}")
        return DemandComponent(
            top_n=self.top_n,
            window=window,
            price_winter=prices[0],
            price_summer=prices[1],
            period_min=self.period_min,
            min_kw=min_kw,
            step_kw=step_kw,
            step_factor=factor,
        )

    def as_dict(self) -> dict[str, Any]:
        found: dict[str, Any] = {
            "window": None if self.window is None else high_load_window_dict(self.window),
            "top_n": self.top_n,
            "price_per_kw": {"winter": self.price_winter, "summer": self.price_summer},
        }
        if not self.plain_peak:
            found[DEMAND_PEAK] = {
                "period_min": self.period_min,
                "min_kw": self.min_kw,
                "step_kw": self.step_kw,
                "step_factor": self.step_factor,
            }
        return found

    @classmethod
    def from_dict(cls, raw: Any, what: str = "demand component") -> DemandComponent:
        """A stored or sent component, exactly its keys, or `invalid_fiscal`. Never coerced."""
        if not isinstance(raw, dict) or set(raw) not in (DEMAND_COMPONENT_KEYS, DEMAND_COMPONENT_KEYS | {DEMAND_PEAK}):
            _refuse(
                "invalid_fiscal",
                f"{what} must carry exactly {sorted(DEMAND_COMPONENT_KEYS)}, and optionally {DEMAND_PEAK!r}",
            )
        prices = raw["price_per_kw"]
        if not isinstance(prices, dict) or set(prices) != DEMAND_PRICE_KEYS:
            _refuse("invalid_fiscal", f"{what}.price_per_kw must carry exactly {sorted(DEMAND_PRICE_KEYS)}")
        window = None if raw["window"] is None else high_load_window_from(raw["window"], f"{what}.window")
        peak = raw.get(DEMAND_PEAK, {"period_min": 60, "min_kw": 0.0, "step_kw": None, "step_factor": 1.0})
        if not isinstance(peak, dict) or set(peak) != DEMAND_PEAK_KEYS:
            _refuse("invalid_fiscal", f"{what}.{DEMAND_PEAK} must carry exactly {sorted(DEMAND_PEAK_KEYS)}")
        return cls(
            top_n=raw["top_n"],
            window=window,
            price_winter=prices["winter"],
            price_summer=prices["summer"],
            period_min=peak["period_min"],
            min_kw=peak["min_kw"],
            step_kw=peak["step_kw"],
            step_factor=peak["step_factor"],
        ).validated(what)


#: An electricity price entry's power level (`PowerLevel`), beside its demand-charge components; absent or `null` for
#: none. A key of its own, not a component: a release before it reads the components exactly and would drop them all.
POWER_LEVEL: Final = "power_level"
POWER_LEVEL_KEYS: Final = frozenset({"level_kw", "window", "outside"})
#: The highest power level accepted (kW): far above any household's, a typing slip refused.
MAX_POWER_LEVEL_KW: Final = 1000.0


@dataclass(frozen=True, slots=True)
class PowerLevel:
    """A power level (Göteborg Energi's tidsindelad tariff: 6, 10, 14 … kW): the hourly mean of net import the
    customer chose not to exceed in its hours, which it may exceed `planning/demand_cost.ALLOWED_EXCEEDANCES` times in
    a rolling 12 months (one more moves the customer to another tariff). Its hours are all hours (`window` `None`),
    the hours of `window`, or (`outside`) the hours `window` does not count: the low-price hours outside a
    demand-charge window. Plans never exceed it, and the import target's hold keeps the hour under it. `period_min`
    (the optional `period_min` key, written only for 15) is the period it is measured over: the clock hour, or the
    quarter hour (`DemandComponent.period_min`)."""

    level_kw: float
    window: HighLoadWindow | None = None
    outside: bool = False
    period_min: int = 60

    @property
    def quarter(self) -> bool:
        return self.period_min == 15

    def validated(self, what: str = POWER_LEVEL) -> PowerLevel:
        level = _finite(self.level_kw, "invalid_fiscal", f"{what}.level_kw")
        if not 0 < level <= MAX_POWER_LEVEL_KW:
            _refuse("invalid_fiscal", f"{what}.level_kw must be above 0 and at most {MAX_POWER_LEVEL_KW:g}")
        if not isinstance(self.outside, bool):
            _refuse("invalid_fiscal", f"{what}.outside must be a boolean")
        window = self.window
        if window is not None:
            window = high_load_window_from(high_load_window_dict(window), f"{what}.window")
        elif self.outside:
            _refuse("invalid_fiscal", f"{what}.outside needs a window")
        if isinstance(self.period_min, bool) or self.period_min not in PEAK_PERIODS:
            _refuse("invalid_fiscal", f"{what}.period_min must be one of {list(PEAK_PERIODS)}")
        return PowerLevel(level_kw=level, window=window, outside=self.outside, period_min=self.period_min)

    def counts(self, start: datetime, tz: str) -> bool:
        """Whether the level holds in the hour starting at `start` on `tz`'s clock (the window with its holidays)."""
        if self.window is None:
            return True
        inside = replace(self.window, tz=tz).window_day(start) is not None
        return inside != self.outside

    def as_dict(self) -> dict[str, Any]:
        found: dict[str, Any] = {
            "level_kw": self.level_kw,
            "window": None if self.window is None else high_load_window_dict(self.window),
            "outside": self.outside,
        }
        if self.period_min != 60:
            found["period_min"] = self.period_min
        return found

    @classmethod
    def from_dict(cls, raw: Any, what: str = POWER_LEVEL) -> PowerLevel:
        """A stored or sent power level, exactly its keys, or `invalid_fiscal`. Never coerced."""
        if not isinstance(raw, dict) or set(raw) not in (POWER_LEVEL_KEYS, POWER_LEVEL_KEYS | {"period_min"}):
            _refuse("invalid_fiscal", f"{what} must carry exactly {sorted(POWER_LEVEL_KEYS)}, and optionally 'period_min'")
        window = None if raw["window"] is None else high_load_window_from(raw["window"], f"{what}.window")
        return cls(
            level_kw=raw["level_kw"], window=window, outside=raw["outside"], period_min=raw.get("period_min", 60)
        ).validated(what)


def demand_components_from(raw: Any) -> tuple[DemandComponent, ...]:
    """A stored or sent list of components (at most `MAX_DEMAND_COMPONENTS`), or `invalid_fiscal`."""
    if not isinstance(raw, list):
        _refuse("invalid_fiscal", f"{DEMAND_COMPONENTS} must be a list")
    if len(raw) > MAX_DEMAND_COMPONENTS:
        _refuse("invalid_fiscal", f"{DEMAND_COMPONENTS} holds at most {MAX_DEMAND_COMPONENTS} components")
    return tuple(
        DemandComponent.from_dict(item, f"{DEMAND_COMPONENTS}[{index}]") for index, item in enumerate(raw)
    )


@dataclass(frozen=True, slots=True)
class GridTariff:
    """An electricity price entry's grid fee beyond the fixed transfer fee: a percentage of the spot price
    (`transfer_percent`, in %), the fee inside the high-load window (`transfer_high`, the area's minor unit per
    kWh, replacing `transfer` there) and that window.

    Each fee is off or on with the person's own figure: no area suggests one, so "on with none" is refused.
    The high-load fee needs a window; the window may stay without it (switched off, kept for next time).

    Beside them, the electricity supplier's two figures, which are no grid fee but belong to the same price entry
    and are written the same way: `supplier_markup` (on each bought kWh, before VAT) and `sell_adjustment` (what a
    sold kWh earns beyond spot, as paid out: no VAT, and negative for a deduction). Each is off or on with a figure,
    and neither is locked where the area's price already includes the grid fee.

    `demand` is the demand charge's components (`DemandComponent`, at most `MAX_DEMAND_COMPONENTS`), empty for none.
    They price nothing: the site measures the hours they count (`site/demand_tracker.py`) and shows the peaks.
    `power_level` is the grid operator's power level (`PowerLevel`), `None` for none: a hard cap in its hours.
    `fee_bands` is the grid fee by time band (`TariffSchedule`, stored without zone or holidays), `None` for none: in
    a band its fee replaces the grid fee (and the high-load one). `sell_fixed` is a fixed price for each sold kWh (a
    feed-in tariff), off or on with a figure: on, a sold kWh earns it in place of spot plus `sell_adjustment`.
    """

    transfer_percent: FiscalOverride = FiscalOverride()
    transfer_high: FiscalOverride = FiscalOverride()
    high_load_window: HighLoadWindow | None = None
    demand: tuple[DemandComponent, ...] = ()
    supplier_markup: FiscalOverride = FiscalOverride()
    sell_adjustment: FiscalOverride = FiscalOverride()
    power_level: PowerLevel | None = None
    fee_bands: TariffSchedule | None = None
    sell_fixed: FiscalOverride = FiscalOverride()

    @property
    def empty(self) -> bool:
        """Nothing stored: the tariff of an entry that never had one."""
        return self == GridTariff()

    def validated(self) -> GridTariff:
        percent = self.transfer_percent.validated("transfer_percent")
        high = self.transfer_high.validated("transfer_high")
        markup = self.supplier_markup.validated(SUPPLIER_MARKUP)
        sell = self.sell_adjustment.validated(SELL_ADJUSTMENT, signed=True)
        fixed = self.sell_fixed.validated(SELL_FIXED)
        for name, fee in (
            ("transfer_percent", percent),
            ("transfer_high", high),
            (SUPPLIER_MARKUP, markup),
            (SELL_ADJUSTMENT, sell),
            (SELL_FIXED, fixed),
        ):
            if fee.enabled and fee.value is None:
                _refuse("invalid_fiscal", f"{name} is on but has no figure (no area suggests one)")
        window = self.high_load_window
        if window is not None:
            window = high_load_window_from(high_load_window_dict(window))
        if high.enabled and window is None:
            _refuse("invalid_fiscal", "transfer_high is on but there is no high_load_window")
        if len(self.demand) > MAX_DEMAND_COMPONENTS:
            _refuse("invalid_fiscal", f"{DEMAND_COMPONENTS} holds at most {MAX_DEMAND_COMPONENTS} components")
        demand = tuple(
            component.validated(f"{DEMAND_COMPONENTS}[{index}]") for index, component in enumerate(self.demand)
        )
        return GridTariff(
            transfer_percent=percent,
            transfer_high=high,
            high_load_window=window,
            demand=demand,
            supplier_markup=markup,
            sell_adjustment=sell,
            power_level=None if self.power_level is None else self.power_level.validated(),
            fee_bands=fee_bands_validated(self.fee_bands),
            sell_fixed=fixed,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "transfer_percent": self.transfer_percent.as_dict(),
            "transfer_high": self.transfer_high.as_dict(),
            HIGH_LOAD_WINDOW: None if self.high_load_window is None else high_load_window_dict(self.high_load_window),
            DEMAND_COMPONENTS: [component.as_dict() for component in self.demand],
            SUPPLIER_MARKUP: self.supplier_markup.as_dict(),
            SELL_ADJUSTMENT: self.sell_adjustment.as_dict(),
            POWER_LEVEL: None if self.power_level is None else self.power_level.as_dict(),
            FEE_BANDS: None if self.fee_bands is None else self.fee_bands.as_list(),
            SELL_FIXED: self.sell_fixed.as_dict(),
        }

    @classmethod
    def from_data(cls, data: Any) -> GridTariff:
        """A price entry's stored grid tariff (its entry data). A missing or unreadable part is off, or no window."""
        fees: dict[str, FiscalOverride] = {}
        for name in GRID_TARIFF_FEES:
            raw = data.get(name)
            try:
                fees[name] = FiscalOverride() if raw is None else FiscalOverride.from_stored(raw, name)
            except AutoSettingsError:
                fees[name] = FiscalOverride()
        for name in SUPPLIER_FEES:
            raw = data.get(name)
            try:
                fees[name] = (
                    FiscalOverride()
                    if raw is None
                    else FiscalOverride.from_stored(raw, name, signed=name == SELL_ADJUSTMENT)
                )
            except AutoSettingsError:
                fees[name] = FiscalOverride()
        window: HighLoadWindow | None = None
        if data.get(HIGH_LOAD_WINDOW) is not None:
            try:
                window = high_load_window_from(data.get(HIGH_LOAD_WINDOW))
            except AutoSettingsError:
                window = None
        demand: tuple[DemandComponent, ...] = ()
        if data.get(DEMAND_COMPONENTS) is not None:
            try:
                demand = demand_components_from(data.get(DEMAND_COMPONENTS))
            except AutoSettingsError:
                demand = ()
        level: PowerLevel | None = None
        if data.get(POWER_LEVEL) is not None:
            try:
                level = PowerLevel.from_dict(data.get(POWER_LEVEL))
            except AutoSettingsError:
                level = None
        bands: TariffSchedule | None = None
        if data.get(FEE_BANDS) is not None:
            try:
                bands = fee_bands_from(data.get(FEE_BANDS))
            except AutoSettingsError:
                bands = None
        try:
            fixed = FiscalOverride() if data.get(SELL_FIXED) is None else FiscalOverride.from_stored(
                data.get(SELL_FIXED), SELL_FIXED
            )
        except AutoSettingsError:
            fixed = FiscalOverride()
        return cls(
            fees["transfer_percent"],
            fees["transfer_high"],
            window,
            demand,
            supplier_markup=fees[SUPPLIER_MARKUP],
            sell_adjustment=fees[SELL_ADJUSTMENT],
            power_level=level,
            fee_bands=bands,
            sell_fixed=fixed,
        )


def fee_bands_from(raw: Any) -> TariffSchedule:
    """A stored or sent list of fee bands (`pricing/tariff_schedule.py`), or `invalid_fiscal`. Never coerced."""
    try:
        return TariffSchedule.from_list(raw)
    except TariffScheduleError as err:
        _refuse("invalid_fiscal", str(err))
        raise  # unreachable: _refuse raises


def fee_bands_validated(bands: TariffSchedule | None) -> TariffSchedule | None:
    """[bands] validated (without a zone: a stored schedule has none), or `invalid_fiscal`."""
    if bands is None:
        return None
    try:
        return bands.validated()
    except TariffScheduleError as err:
        _refuse("invalid_fiscal", str(err))
        raise  # unreachable: _refuse raises


@dataclass(frozen=True, slots=True)
class AreaAutoSettings:
    """One area's fiscal overrides, inside one charger's record.

    Per area because fee figures are in that area's currency; carrying a value across an
    area change would apply öre in Finland.

    `grid_tariff` is the electricity price entry's grid tariff (`GridTariff`) when the row is that entry's: it
    rides along so every reader that resolves the fees from a row (`auto_controller.fiscal_choice_for`) prices
    with it, but it is never part of the settings record (`as_dict`, the wire's `overrides[]` rows): a charger's
    own row has none.
    """

    area_id: str
    vat: FiscalOverride = FiscalOverride()
    tax: FiscalOverride = FiscalOverride()
    transfer: FiscalOverride = FiscalOverride()
    grid_tariff: GridTariff | None = None

    def validated(self) -> AreaAutoSettings:
        if not isinstance(self.area_id, str) or not self.area_id:
            _refuse("invalid_area", "an area override needs an area id")
        return AreaAutoSettings(
            area_id=self.area_id,
            vat=self.vat.validated(f"vat for {self.area_id}"),
            tax=self.tax.validated(f"tax for {self.area_id}"),
            transfer=self.transfer.validated(f"transfer for {self.area_id}"),
            grid_tariff=self.grid_tariff,
        )

    def fees_only(self) -> AreaAutoSettings:
        """The row without the price entry's grid tariff: what the settings record carries and compares."""
        return self if self.grid_tariff is None else replace(self, grid_tariff=None)

    def as_dict(self) -> dict[str, Any]:
        return {
            "area_id": self.area_id,
            "vat": self.vat.as_dict(),
            "tax": self.tax.as_dict(),
            "transfer": self.transfer.as_dict(),
        }

    @classmethod
    def from_stored(cls, raw: Any) -> AreaAutoSettings:
        """This area override as stored, or a refusal: no field is invented."""
        stored = _exact_shape(
            raw,
            frozenset({"area_id", "vat", "tax", "transfer"}),
            "invalid_area",
            "a stored area override",
        )
        return cls(
            area_id=stored["area_id"],
            vat=FiscalOverride.from_stored(stored["vat"], "vat"),
            tax=FiscalOverride.from_stored(stored["tax"], "tax"),
            transfer=FiscalOverride.from_stored(stored["transfer"], "transfer"),
        ).validated()


@dataclass(frozen=True, slots=True)
class TargetSocIntent:
    """What a person chose about charging to a state of charge, and nothing live.

    Which vehicle and what target. The vehicle's current state of charge is absent: it is
    not intent, and storing it would bump the revision whenever the car reported.
    """

    vehicle_id: str | None = None
    target_percent: float | None = None

    def validated(self) -> TargetSocIntent:
        if self.vehicle_id is not None and (not isinstance(self.vehicle_id, str) or not self.vehicle_id):
            _refuse("invalid_target", "vehicle_id must be a non-empty string or absent")
        target = self.target_percent
        if target is not None:
            target = _finite(target, "invalid_target", "target_percent")
            if not 0 <= target <= 100:
                _refuse("invalid_target", "target_percent must be between 0 and 100")
        return TargetSocIntent(vehicle_id=self.vehicle_id, target_percent=target)

    def as_dict(self) -> dict[str, Any]:
        return {"vehicle_id": self.vehicle_id, "target_percent": self.target_percent}

    @classmethod
    def from_stored(cls, raw: Any) -> TargetSocIntent:
        """This target as stored, or a refusal: an absent field is not "the default"."""
        stored = _exact_shape(
            raw,
            frozenset({"vehicle_id", "target_percent"}),
            "invalid_target",
            "a stored target",
        )
        return cls(
            vehicle_id=stored["vehicle_id"], target_percent=stored["target_percent"]
        ).validated()


@dataclass(frozen=True, slots=True)
class PauseIntent:
    """A manual override that suspends Auto's execution, and the instant it ends.

    Choices: until the next planned period, until tomorrow (next local midnight in the
    market zone), or until resumed. A bounded choice is resolved by the execution boundary
    to one aware instant at admission, so expiry is a comparison against the clock and a
    restart resumes the same decision. `admitted_at` records when it began.

    `manual` is the pause a person's Start or Stop takes: no instant ends it, the plug-in session does
    (`scope`), and `action` says which of the two set it. Both are carried only by a manual pause.
    """

    choice: PauseChoice | None = None
    admitted_at: datetime | None = None
    expires_at: datetime | None = None
    action: str | None = None
    scope: str | None = None

    @property
    def manual(self) -> bool:
        """Whether a person's Start or Stop paused Auto for the plug-in session."""
        return self.choice == PAUSE_MANUAL

    @property
    def admitted(self) -> bool:
        """Whether a pause is admitted at all, whatever its expiry now says."""
        return self.choice is not None

    def ended_at(self, now: datetime) -> bool:
        """Whether this pause's own expiry instant has been reached."""
        return self.expires_at is not None and now >= self.expires_at

    def is_active_at(self, now: datetime) -> bool:
        """Whether this pause still suspends execution at [now].

        An expired-but-uncleared intent is not active; the record is cleared when the execution
        boundary next settles it (`AutoExecutor.async_settle_pause`).
        """
        return self.admitted and not self.ended_at(now)

    def as_dict(self) -> dict[str, Any]:
        stored: dict[str, Any] = {
            "choice": self.choice,
            "admitted_at": None if self.admitted_at is None else self.admitted_at.isoformat(),
            "expires_at": None if self.expires_at is None else self.expires_at.isoformat(),
        }
        if self.manual:
            # Additive: written only for a manual pause, so every other pause is stored as before.
            stored["action"] = self.action
            stored["scope"] = self.scope
        return stored

    @classmethod
    def from_stored(cls, raw: Any) -> PauseIntent:
        """A stored pause intent, or a refusal: every field checked, none coerced."""
        stored = _exact_shape(
            raw,
            frozenset(cls().as_dict()),
            "invalid_pause",
            "a stored pause intent",
            optional=frozenset({"action", "scope"}),
        )
        choice = stored["choice"]
        if choice is not None and choice not in STORED_PAUSE_CHOICES:
            _refuse("invalid_pause", "a stored pause choice is not one this release knows")
        return cls(
            choice=choice,
            admitted_at=_stored_instant(stored["admitted_at"], "admitted_at"),
            expires_at=_stored_instant(stored["expires_at"], "expires_at"),
            action=stored.get("action"),
            scope=stored.get("scope"),
        ).validated()

    def validated(self) -> PauseIntent:
        """The same intent, or a refusal naming what cannot be true of a pause."""
        if self.choice is not None and self.choice not in STORED_PAUSE_CHOICES:
            _refuse("invalid_pause", f"{self.choice!r} is not a pause choice this release knows")
        if self.manual:
            if self.action not in MANUAL_ACTIONS or self.scope not in MANUAL_SCOPES:
                _refuse("invalid_pause", "a manual pause names the Start or Stop that set it and its plug-in")
        elif self.action is not None or self.scope is not None:
            _refuse("invalid_pause", "only a manual pause carries an action and a plug-in")
        for moment, what in ((self.admitted_at, "admitted_at"), (self.expires_at, "expires_at")):
            if moment is not None and moment.tzinfo is None:
                _refuse("invalid_pause", f"a pause's {what} must be timezone-aware")
        if self.choice is None:
            if self.expires_at is not None or self.admitted_at is not None:
                _refuse("invalid_pause", "an absent pause carries no instants")
            return self
        if self.choice in (PAUSE_UNTIL_RESUMED, PAUSE_MANUAL):
            if self.expires_at is not None:
                # "Until I resume" has no expiry, nor does a manual pause (its plug-in ends it); storing one
                # would silently end it.
                _refuse("invalid_pause", "an indefinite pause cannot carry an expiry")
            return self
        if self.expires_at is None:
            _refuse("invalid_pause", f"a {self.choice} pause needs the instant it ends at")
        if self.admitted_at is not None and self.expires_at <= self.admitted_at:
            _refuse("invalid_pause", "a pause must end after it was admitted")
        return self


def _stored_instant(value: Any, what: str) -> datetime | None:
    """A stored timestamp, or `None`, or a refusal: never a naive datetime."""
    if value is None:
        return None
    if not isinstance(value, str):
        _refuse("invalid_pause", f"a stored {what} must be a timestamp string or null")
    parsed = dt_util.parse_datetime(value)
    if parsed is None or parsed.tzinfo is None:
        _refuse("invalid_pause", f"a stored {what} must be a timezone-aware timestamp")
    return parsed


def is_calendar_entity(value: Any) -> bool:
    """Whether `value` is shaped as a calendar entity id (`calendar.<object id>`); whether it exists is not asked."""
    return (
        isinstance(value, str)
        and value.startswith("calendar.")
        and len(value) > len("calendar.")
        and value == value.strip()
        and " " not in value
    )


#: Every day of the week, as ISO weekday numbers (Monday is 1, Sunday is 7): the daily departure's default.
ALL_WEEKDAYS: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7)


@dataclass(frozen=True, slots=True)
class AutoSettings:
    """One charger's Auto settings, as stored. Frozen, so a revision is a new value.

    Fields that could steer a charge have no default unless it cannot be unsafe: energy,
    period cap and departure do; current, area, vehicle and fiscal figures do not. The `phases` a release
    before 1.5 stored is not a setting: the store reads it once for its migration (`legacy_phases`,
    `planning/phases.py`) and keeps it nowhere here.
    """

    revision: int = 0
    area_id: str | None = None
    overrides: tuple[AreaAutoSettings, ...] = ()
    amps: int | None = None
    requested_kwh: float = DEFAULT_REQUESTED_KWH
    #: "Fill": a manual need that is the battery's room (to the car's own limit) at each calculation, so it
    #: follows the car; without a known room `requested_kwh` stands. Ignored by a target.
    fill_to_limit: bool = False
    #: A hard cap on the charge periods (1 to 8), or `None`: automatic (the planner weighs a start cost per
    #: period). Stored under `periods`; a record from before it, which has `max_periods`, is read as automatic.
    max_periods: int | None = DEFAULT_MAX_PERIODS
    departure_enabled: bool = True
    departure: time = DEFAULT_DEPARTURE
    #: The local date (in the area's zone) the departure falls on, or `None` for a daily departure
    #: (the next occurrence of `departure`). Ranges against today are the controller's to judge, at the
    #: write; a date that has gone by is ignored by planning and cleared by the next write.
    departure_date: date | None = None
    #: The weekdays (ISO numbers, Monday is 1, in ascending order) a daily departure applies on. On any other
    #: day there is no departure and the plan runs to the next day in the set. A `departure_date` the person
    #: chose overrides it. Everything is the default, every day.
    departure_weekdays: tuple[int, ...] = ALL_WEEKDAYS
    #: A Home Assistant calendar (`calendar.*`) whose events are departures (`planning/calendar_departure.py`): an
    #: day's first event replaces the daily departure on its day, and a target in its text is the plan's for it. `None`: none.
    departure_calendar: str | None = None
    #: The calendar alone decides (`calendar_departure.calendar_only`): a day without an event has no departure, and
    #: the daily departure is used only while the calendar cannot be read. A chosen date still wins.
    departure_calendar_only: bool = False
    #: Suspends automatic execution; a paused charger keeps calculating. Whether it is
    #: still in force is answered by `pause.is_active_at(now)`.
    pause: PauseIntent = field(default_factory=PauseIntent)
    driver: EnergyDriver = DRIVER_MANUAL_KWH
    target: TargetSocIntent = field(default_factory=TargetSocIntent)
    #: What the system optimizes for (`STORED_STRATEGIES`).
    strategy: str = STRATEGY_CHEAPEST
    #: Which phones hear about which events (`notifications/settings.py`). Not a planning input: a
    #: change of it plans nothing differently.
    notifications: NotificationSettings = field(default_factory=NotificationSettings)
    #: The vehicles that can charge here (device ids, in a stable order), or `None` for every detected
    #: vehicle. Read only by vehicle identification; an id no longer detected is kept and ignored.
    vehicle_ids: tuple[str, ...] | None = None
    #: How the plugged-in vehicle is found when more than one can charge here (`IDENTIFY_MODES`).
    identify_mode: str = IDENTIFY_AUTOMATIC
    #: The camera that helps tell which car is plugged in (`vehicles/camera_settings.py`), or `None`: no camera.
    identify_camera: CameraSettings | None = None
    #: Whether Home Assistant users who are not administrators may change this charger's strategy and plan
    #: (`api/settings.py`'s `NON_ADMIN_FIELDS`); an administrator's choice, off by default. Not a planning input.
    users_change_plan: bool = False
    #: If the car cannot be ready by the departure under the site's import target (`IF_NOT_READY_CHOICES`).
    if_not_ready: str = IF_NOT_READY_ASK
    #: Fields a later release stored that this one does not know, as they were: not used here, but written back so a save in this
    #: release does not lose them. Not part of equality or the repr.
    _later_release: tuple[tuple[str, Any], ...] = field(default=(), compare=False, repr=False)

    @property
    def execution_paused(self) -> bool:
        """Whether a pause is admitted, as the stored record states it.

        Whether it is still in force needs a clock and is not answered here.
        """
        return self.pause.admitted

    def override_for(self, area_id: str) -> AreaAutoSettings:
        """This area's overrides, or an all-off record when it has none.

        An all-off override means "add nothing", which is right for an area with no stored choice.
        """
        for overrides in self.overrides:
            if overrides.area_id == area_id:
                return overrides
        return AreaAutoSettings(area_id=area_id)

    def with_override(self, overrides: AreaAutoSettings) -> AutoSettings:
        """The same settings with one area's overrides replaced, others untouched."""
        kept = tuple(item for item in self.overrides if item.area_id != overrides.area_id)
        return replace(self, overrides=kept + (overrides.validated(),))

    def missing_for_auto(self) -> tuple[str, ...]:
        """Which Auto inputs are still absent, as stable names in a stable order.

        Fiscal components are not here: a missing catalogue suggestion is resolved during
        calculation and reported as its own reason.
        """
        missing: list[str] = []
        if not self.area_id:
            missing.append("area")
        if not isinstance(self.amps, int) or isinstance(self.amps, bool) or self.amps <= 0:
            missing.append("amps")
        if self.driver == DRIVER_TARGET_SOC:
            if not self.target.vehicle_id:
                missing.append("vehicle")
            if self.target.target_percent is None:
                missing.append("target_percent")
        return tuple(missing)

    def validated(self) -> AutoSettings:
        """The same settings, or a refusal naming the first thing that cannot be stored.

        No clamping: a caller asking for 9 periods gets an error, not a different stored setting.
        """
        if self.driver not in (DRIVER_MANUAL_KWH, DRIVER_TARGET_SOC):
            _refuse("invalid_driver", f"{self.driver!r} is not an energy driver this release knows")
        if self.strategy not in STORED_STRATEGIES:
            _refuse("invalid_strategy", f"{self.strategy!r} is not a strategy this release can store")
        if self.area_id is not None and (not isinstance(self.area_id, str) or not self.area_id):
            _refuse("invalid_area", "area_id must be a non-empty string or absent")
        if self.amps is not None:
            if isinstance(self.amps, bool) or not isinstance(self.amps, int) or not 1 <= self.amps <= 80:
                _refuse("invalid_amps", "amps must be a whole number of amperes when it is set")
        if self.max_periods is not None and (
            isinstance(self.max_periods, bool)
            or not isinstance(self.max_periods, int)
            or not MIN_PERIODS <= self.max_periods <= MAX_PERIODS
        ):
            _refuse("invalid_periods", "max_periods must be automatic (None) or a whole number between 1 and 8")
        _positive(self.requested_kwh, "invalid_energy", "requested_kwh")
        if not isinstance(self.fill_to_limit, bool):
            _refuse("invalid_energy", "fill_to_limit must be a boolean")
        if not isinstance(self.users_change_plan, bool):
            _refuse("invalid_permission", "users_change_plan must be a boolean")
        if self.if_not_ready not in IF_NOT_READY_CHOICES:
            _refuse("invalid_departure", "if_not_ready must be ask, release or hold")
        if not isinstance(self.departure, time) or self.departure.tzinfo is not None:
            _refuse("invalid_departure", "departure must be a local wall time")
        if not isinstance(self.departure_enabled, bool):
            _refuse("invalid_departure", "the departure switch must be a boolean")
        if self.departure_date is not None and (
            not isinstance(self.departure_date, date) or isinstance(self.departure_date, datetime)
        ):
            _refuse("invalid_departure", "departure_date must be a calendar date or absent")
        if (
            not isinstance(self.departure_weekdays, tuple)
            or not self.departure_weekdays
            or any(isinstance(day, bool) or not isinstance(day, int) or not 1 <= day <= 7 for day in self.departure_weekdays)
            or len(set(self.departure_weekdays)) != len(self.departure_weekdays)
        ):
            _refuse("invalid_departure", "departure_weekdays must be one or more different weekdays, 1 (Monday) to 7 (Sunday)")
        if self.departure_calendar is not None and not is_calendar_entity(self.departure_calendar):
            _refuse("invalid_departure", "departure_calendar must be a calendar entity id or absent")
        if not isinstance(self.departure_calendar_only, bool):
            _refuse("invalid_departure", "departure_calendar_only must be a boolean")
        if not isinstance(self.execution_paused, bool):
            _refuse("invalid_pause", "execution_paused must be a boolean")
        seen: set[str] = set()
        for overrides in self.overrides:
            overrides.validated()
            if overrides.area_id in seen:
                _refuse("invalid_area", f"{overrides.area_id!r} has two override records")
            seen.add(overrides.area_id)
        if self.target is None:
            _refuse("invalid_target", "the target record must be present, even when empty")
        if self.pause is None:
            _refuse("invalid_pause", "the pause record must be present, even when absent")
        try:
            notifications = self.notifications.validated()
        except (NotificationSettingsError, AttributeError) as err:
            _refuse("invalid_notifications", str(err))
        vehicle_ids = self.vehicle_ids
        if vehicle_ids is not None:
            if (
                not isinstance(vehicle_ids, tuple)
                or not vehicle_ids
                or any(not isinstance(item, str) or not item for item in vehicle_ids)
                or len(set(vehicle_ids)) != len(vehicle_ids)
            ):
                _refuse("invalid_vehicles", "vehicle_ids must be one or more different vehicle ids, or absent")
            vehicle_ids = tuple(sorted(vehicle_ids))
        if self.identify_mode not in IDENTIFY_MODES:
            _refuse("invalid_vehicles", f"identify_mode must be one of {IDENTIFY_MODES}")
        identify_camera = self.identify_camera
        if identify_camera is not None:
            try:
                identify_camera = identify_camera.validated()
            except (CameraSettingsError, AttributeError) as err:
                _refuse("invalid_camera", str(err))
        target = self.target.validated()
        return replace(
            self,
            requested_kwh=float(self.requested_kwh),
            overrides=tuple(sorted(self.overrides, key=lambda item: item.area_id)),
            departure_weekdays=tuple(sorted(self.departure_weekdays)),
            target=target,
            pause=self.pause.validated(),
            notifications=notifications,
            vehicle_ids=vehicle_ids,
            identify_camera=identify_camera,
        )

    def with_target_vehicle(self, vehicle_id: str | None, remembered: float | None) -> AutoSettings:
        """The same settings planning for `vehicle_id`, with `remembered` (the car's own target,
        `vehicle_properties`) when it has one.

        A vehicle with none keeps the target as it stands (it becomes that vehicle's). The departure stays
        the charger's.
        """
        percent = self.target.target_percent if remembered is None else remembered
        return replace(self, target=TargetSocIntent(vehicle_id=vehicle_id, target_percent=percent))

    def as_dict(self) -> dict[str, Any]:
        stored: dict[str, Any] = {
            "revision": self.revision,
            "area_id": self.area_id,
            "overrides": [item.as_dict() for item in self.overrides],
            "amps": self.amps,
            "requested_kwh": self.requested_kwh,
            # Not `max_periods`: a record that has that key is from before automatic periods (`from_stored`).
            "periods": self.max_periods,
            "departure_enabled": self.departure_enabled,
            "departure": f"{self.departure.hour:02d}:{self.departure.minute:02d}",
            "pause": self.pause.as_dict(),
            "driver": self.driver,
            "target": self.target.as_dict(),
            "strategy": self.strategy,
        }
        if self.departure_date is not None:
            # Additive: written only when set, so a record without a date stays what an older release
            # reads, and a stored record without the key is simply a daily departure.
            stored["departure_date"] = self.departure_date.isoformat()
        if self.departure_weekdays != ALL_WEEKDAYS:
            # Additive too: written only when some weekday is left out.
            stored["departure_weekdays"] = list(self.departure_weekdays)
        if self.departure_calendar is not None:
            # Additive: written only once chosen.
            stored["departure_calendar"] = self.departure_calendar
        if self.departure_calendar_only:
            # Additive too: written only when set.
            stored["departure_calendar_only"] = True
        if not self.notifications.is_default:
            # Additive as well: written only once a person chose something.
            stored["notifications"] = self.notifications.as_stored()
        if self.fill_to_limit:
            # Additive too: written only when set.
            stored["fill_to_limit"] = True
        if self.vehicle_ids is not None:
            # Additive, as are the two below: written only once chosen.
            stored["vehicle_ids"] = list(self.vehicle_ids)
        if self.identify_mode != IDENTIFY_AUTOMATIC:
            stored["identify_mode"] = self.identify_mode
        if self.identify_camera is not None:
            stored["identify_camera"] = self.identify_camera.as_dict()
        if self.users_change_plan:
            # Additive too: written only when an administrator turned it on.
            stored["users_change_plan"] = True
        if self.if_not_ready != IF_NOT_READY_ASK:
            # Additive: written only once chosen.
            stored["if_not_ready"] = self.if_not_ready
        # What a later release stored and this one leaves alone, written back as it was read. Never over a field of
        # this release's own: a key it knows is never kept there (`from_stored`).
        for key, value in self._later_release:
            stored.setdefault(key, value)
        return stored

    @classmethod
    def from_stored(cls, raw: Any) -> AutoSettings:
        """A stored record, or a refusal; the caller logs it once and uses the defaults.

        A field this release does not know is a later release's: it plays no part
        here and is kept as it was (`_later_release`), so going back to this release, and forward again, keeps it.
        """
        # `periods` (this release) or `max_periods` (before automatic periods, migrated below).
        expected = frozenset(cls().as_dict()) - {"periods"}
        optional = frozenset(
            {
                "departure_date", "departure_weekdays", "notifications", "fill_to_limit", "vehicle_ids",
                "identify_mode", "identify_camera", "periods", "max_periods", "users_change_plan", "if_not_ready",
                "departure_calendar", "departure_calendar_only",
                # A release before 1.5 stored the phases here; read by the store for its migration alone
                # (`AutoSettingsStore.legacy_phases`), never by this record.
                "phases",
            }
        )
        stored = _exact_shape(
            raw, expected, "unknown_field", "a stored settings record", optional=optional, later_fields=True
        )
        revision = stored["revision"]
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            _refuse("invalid_number", "a stored revision must be a non-negative whole number")
        stop = stored["departure"]
        if not isinstance(stop, str):
            _refuse("invalid_departure", "a stored departure must be a wall time string")
        try:
            departure = time.fromisoformat(stop)
        except ValueError:
            _refuse("invalid_departure", "a stored departure must be a wall time")
        if departure.tzinfo is not None:
            _refuse("invalid_departure", "a stored departure must be an area-local wall time")
        overrides = stored["overrides"]
        if not isinstance(overrides, list):
            _refuse("invalid_area", "stored overrides must be a list")
        departure_date = None
        stored_date = stored.get("departure_date")
        if stored_date is not None:
            if not isinstance(stored_date, str):
                _refuse("invalid_departure", "a stored departure date must be an ISO date string")
            try:
                departure_date = date.fromisoformat(stored_date)
            except ValueError:
                _refuse("invalid_departure", "a stored departure date must be an ISO date")
        weekdays = stored.get("departure_weekdays", list(ALL_WEEKDAYS))
        if not isinstance(weekdays, list):
            _refuse("invalid_departure", "stored departure weekdays must be a list")
        notifications = NotificationSettings()
        if "notifications" in stored:
            try:
                notifications = NotificationSettings.from_stored(stored["notifications"])
            except NotificationSettingsError:
                _refuse("invalid_notifications", "stored notification settings are not readable")
        vehicle_ids = stored.get("vehicle_ids")
        if vehicle_ids is not None and not isinstance(vehicle_ids, list):
            _refuse("invalid_vehicles", "stored vehicle ids must be a list")
        try:
            identify_camera = CameraSettings.from_stored(stored.get("identify_camera"))
        except CameraSettingsError:
            # Only the camera is lost (it is chosen again), never the rest of the record.
            _LOGGER.warning("SpotNav could not read a charger's stored camera; it is no longer used")
            identify_camera = None
        return cls(
            revision=revision,
            area_id=stored["area_id"],
            overrides=tuple(AreaAutoSettings.from_stored(item) for item in overrides),
            amps=stored["amps"],
            requested_kwh=stored["requested_kwh"],
            fill_to_limit=stored.get("fill_to_limit", False),
            # The one-time migration: a record from before automatic periods stored a number under
            # `max_periods`, the old default 1 for most; it becomes automatic. Saved with `periods` from then on.
            max_periods=stored["periods"] if "periods" in stored else DEFAULT_MAX_PERIODS,
            departure_enabled=stored["departure_enabled"],
            departure=departure,
            departure_date=departure_date,
            departure_weekdays=tuple(weekdays),
            departure_calendar=stored.get("departure_calendar"),
            departure_calendar_only=stored.get("departure_calendar_only", False),
            pause=PauseIntent.from_stored(stored["pause"]),
            driver=stored["driver"],
            target=TargetSocIntent.from_stored(stored["target"]),
            strategy=stored["strategy"],
            notifications=notifications,
            vehicle_ids=None if vehicle_ids is None else tuple(vehicle_ids),
            identify_mode=stored.get("identify_mode", IDENTIFY_AUTOMATIC),
            identify_camera=identify_camera,
            users_change_plan=stored.get("users_change_plan", False),
            if_not_ready=stored.get("if_not_ready", IF_NOT_READY_ASK),
            _later_release=later_release_fields(stored, expected, optional),
        ).validated()


@dataclass(frozen=True, slots=True)
class StoredProposal:
    """A proposal summary, kept so a restart can say what the last calculation produced.

    Counts, timestamps, money and period bounds only; never the interval array or raw documents.
    """

    calculated_at: datetime
    state: str
    reason: str | None
    settings_revision: int
    area_id: str
    slots_needed: int
    priced_slots: int
    unpriced_slots: int
    delivered_kwh: float
    estimated_cost: float
    distance_mil: float
    period_starts: tuple[str, ...]
    period_ends: tuple[str, ...] = ()
    price_identity: str | None = None
    unpriced: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "calculated_at": self.calculated_at.isoformat(),
            "state": self.state,
            "reason": self.reason,
            "settings_revision": self.settings_revision,
            "area_id": self.area_id,
            "slots_needed": self.slots_needed,
            "priced_slots": self.priced_slots,
            "unpriced_slots": self.unpriced_slots,
            "delivered_kwh": self.delivered_kwh,
            "estimated_cost": self.estimated_cost,
            "distance_mil": self.distance_mil,
            "period_starts": list(self.period_starts),
            "period_ends": list(self.period_ends),
            "price_identity": self.price_identity,
            "unpriced": self.unpriced,
        }

    @classmethod
    def from_stored(cls, raw: Any) -> StoredProposal:
        """A stored proposal summary, or a refusal: every field is checked, none coerced.

        Read strictly (`True` is not `1`, counts agree with each other and with the periods,
        instants are aware, state, reason and unpriced flag agree) so a dump never shows a
        number no calculation produced.
        """
        stored = _exact_shape(
            raw,
            frozenset(
                cls(
                    calculated_at=datetime.min,
                    state="",
                    reason=None,
                    settings_revision=0,
                    area_id="",
                    slots_needed=0,
                    priced_slots=0,
                    unpriced_slots=0,
                    delivered_kwh=0.0,
                    estimated_cost=0.0,
                    distance_mil=0.0,
                    period_starts=(),
                    period_ends=(),
                ).as_dict()
            ),
            "unknown_field",
            "a stored proposal",
        )
        stamp = stored["calculated_at"]
        if not isinstance(stamp, str):
            _refuse("invalid_proposal", "a stored proposal needs a calculation time string")
        calculated_at = dt_util.parse_datetime(stamp)
        if calculated_at is None or calculated_at.tzinfo is None:
            _refuse("invalid_proposal", "a stored proposal needs an aware calculation time")
        slots_needed = _stored_count(stored["slots_needed"], "slots_needed")
        priced_slots = _stored_count(stored["priced_slots"], "priced_slots")
        unpriced_slots = _stored_count(stored["unpriced_slots"], "unpriced_slots")
        if priced_slots + unpriced_slots != slots_needed:
            _refuse("invalid_proposal", "a stored proposal's slot counts must agree")
        unpriced = stored["unpriced"]
        if not isinstance(unpriced, bool):
            _refuse("invalid_proposal", "a stored proposal's unpriced flag must be a boolean")
        if unpriced != (unpriced_slots > 0):
            _refuse("invalid_proposal", "a stored proposal's unpriced flag must match its counts")
        state = stored["state"]
        reason = stored["reason"]
        expected_state = "proposal_unpriced" if unpriced else "proposal_ready"
        if state not in PROPOSAL_STATES or state != expected_state:
            _refuse("invalid_proposal", "a stored proposal's state must match its unpriced flag")
        if reason not in PROPOSAL_REASONS or reason not in _PROPOSAL_REASONS_BY_FLAG[unpriced]:
            _refuse("invalid_proposal", "a stored proposal's reason must match its unpriced flag")
        area_id = stored["area_id"]
        if not isinstance(area_id, str) or not area_id:
            _refuse("invalid_proposal", "a stored proposal needs an area id")
        identity = stored["price_identity"]
        if identity is not None and not isinstance(identity, str):
            _refuse("invalid_proposal", "a stored proposal's price identity must be text or null")
        starts = _stored_instants(stored["period_starts"], "period_starts")
        ends = _stored_instants(stored["period_ends"], "period_ends")
        if len(starts) != len(ends):
            _refuse("invalid_proposal", "a stored proposal needs one end per period start")
        previous_end: datetime | None = None
        for start, end in zip(starts, ends):
            if end <= start:
                _refuse("invalid_proposal", "a stored proposal's periods must end after they start")
            if previous_end is not None and start < previous_end:
                _refuse("invalid_proposal", "a stored proposal's periods must be ordered")
            previous_end = end
        if slots_needed == 0:
            if starts:
                _refuse("invalid_proposal", "a stored proposal with no slots cannot have periods")
        elif not starts or len(starts) > slots_needed:
            _refuse("invalid_proposal", "a stored proposal's periods must fit its slot count")
        return cls(
            calculated_at=calculated_at,
            state=state,
            reason=reason,
            settings_revision=_stored_count(stored["settings_revision"], "settings_revision"),
            area_id=area_id,
            slots_needed=slots_needed,
            priced_slots=priced_slots,
            unpriced_slots=unpriced_slots,
            delivered_kwh=_stored_number(stored["delivered_kwh"], "delivered_kwh", minimum=0.0),
            estimated_cost=_stored_number(stored["estimated_cost"], "estimated_cost"),
            distance_mil=_stored_number(stored["distance_mil"], "distance_mil", minimum=0.0),
            period_starts=tuple(item.isoformat() for item in starts),
            period_ends=tuple(item.isoformat() for item in ends),
            price_identity=identity,
            unpriced=unpriced,
        )


@dataclass(frozen=True, slots=True)
class EnergyBaseline:
    """`manual_kwh`'s delivered-energy baseline: the charger's cumulative energy register
    reading when a plan began counting toward the current departure occurrence (or, with no
    departure, the current plug-in or charge).

    It keeps `auto_controller._energy_for` from buying already-delivered energy twice.
    Stored beside `settings`/`proposal` (see `AutoSettingsStore._document`), not in
    `AutoSettings`: it is not a setting and a write must not look like a settings edit.

    `register_kwh` is `None` when no baseline could be captured for the current
    `departure_key`; that reads as "cannot subtract" (and hybrid may not credit forecast
    sun), not zero. `departure_key` is the resolved departure instant (ISO text), the plug-in
    it counts from (`plugin:` and its instant), the charge it counts from (`charge:` and its
    start) or the sentinel `"no_deadline"`; a different key starts a fresh epoch.

    Added later, written only when known (an older record has none of them):

    * `started_at`: when this epoch began (the plug-in itself for a plug-in's count), so a
      charger's recorded sessions can be counted from it;
    * `last_register_kwh`, `last_register_at`: the last reading accepted, and when; a reading that
      climbs faster than the charger can deliver is not accepted (`auto_controller.advance_register`);
    * `pending_drop_kwh`, `pending_drop_at`, `pending_drop_count`: a reading below the last one that
      has not yet held long enough to count as a register that started again;
    * `carried_kwh`: energy counted before the register started again, still part of this epoch;
    * `remaining_kwh`, `delivered_kwh`: the last remainder, and the energy delivered, the register
      vouched for, kept while it cannot be read;
    * `met_at`: when the need was first found delivered in this epoch;
    * `previous_register_kwh`: the reading believed before the last one, so a rise that falls straight
      back is told from a register that started again;
    * `rejected_kwh`, `rejected_at`, `rejected_mark_s`: a reading that climbed further than the charger
      can deliver, when it changed, and the charge clock then; believed only if a later, different
      reading holds at or above it and is deliverable from it;
    * `met_requested_kwh`: the request when the need was met, so a raised request is told from a count
      that wavers;
    * `charge_mark_s`: the charger's charge clock at the last believed reading
      (`ChargingController.charging_seconds`), so a rise is judged by the charging time since;
    * `register_entity`: the entity the readings came from. Another register counts from another origin, so a
      count never runs across two (`auto_controller.follow_register`). A record from before it was written is
      taken, when loaded, as the register the charger's entry names then (`configured_register_entity`).
    """

    register_kwh: float | None
    departure_key: str
    started_at: datetime | None = None
    last_register_kwh: float | None = None
    carried_kwh: float = 0.0
    remaining_kwh: float | None = None
    last_register_at: datetime | None = None
    pending_drop_kwh: float | None = None
    pending_drop_at: datetime | None = None
    pending_drop_count: int = 0
    delivered_kwh: float | None = None
    met_at: datetime | None = None
    previous_register_kwh: float | None = None
    rejected_kwh: float | None = None
    rejected_at: datetime | None = None
    rejected_mark_s: float | None = None
    charge_mark_s: float | None = None
    met_requested_kwh: float | None = None
    register_entity: str | None = None

    def as_dict(self) -> dict[str, Any]:
        record: dict[str, Any] = {"register_kwh": self.register_kwh, "departure_key": self.departure_key}
        if self.register_entity is not None:
            record["register_entity"] = self.register_entity
        for name in _BASELINE_INSTANTS:
            value = getattr(self, name)
            if value is not None:
                record[name] = value.isoformat()
        for name in _BASELINE_READINGS:
            value = getattr(self, name)
            if value is not None:
                record[name] = value
        if self.carried_kwh:
            record["carried_kwh"] = self.carried_kwh
        if self.pending_drop_count:
            record["pending_drop_count"] = self.pending_drop_count
        return record

    @classmethod
    def from_stored(cls, raw: Any) -> EnergyBaseline:
        stored = _exact_shape(
            raw, frozenset({"register_kwh", "departure_key"}), "invalid_energy_baseline",
            "a stored energy baseline",
            optional=frozenset(
                {
                    *_BASELINE_INSTANTS,
                    "last_register_kwh",
                    "carried_kwh",
                    "remaining_kwh",
                    "pending_drop_kwh",
                    "pending_drop_count",
                    "delivered_kwh",
                    "previous_register_kwh",
                    "rejected_kwh",
                    "rejected_mark_s",
                    "charge_mark_s",
                    "met_requested_kwh",
                    "register_entity",
                }
            ),
        )
        register_entity = stored.get("register_entity")
        if register_entity is not None and (not isinstance(register_entity, str) or not register_entity):
            _refuse("invalid_energy_baseline", "a stored energy baseline's register must be an entity")
        register_kwh = stored["register_kwh"]
        if register_kwh is not None:
            register_kwh = _finite(register_kwh, "invalid_energy_baseline", "register_kwh")
        departure_key = stored["departure_key"]
        if not isinstance(departure_key, str) or not departure_key:
            _refuse("invalid_energy_baseline", "a stored energy baseline needs a departure key")
        instants: dict[str, datetime | None] = {}
        for name in _BASELINE_INSTANTS:
            raw_instant = stored.get(name)
            if raw_instant is None:
                instants[name] = None
                continue
            parsed = dt_util.parse_datetime(raw_instant) if isinstance(raw_instant, str) else None
            if parsed is None or parsed.tzinfo is None:
                _refuse("invalid_energy_baseline", "a stored energy baseline's instants must be instants")
            instants[name] = parsed
        numbers: dict[str, float | None] = {}
        for name in (*_BASELINE_READINGS, "carried_kwh"):
            value = stored.get(name)
            numbers[name] = None if value is None else _finite(value, "invalid_energy_baseline", name)
        for name in ("carried_kwh", "remaining_kwh", "delivered_kwh"):
            value = numbers[name]
            if value is not None and value < 0:
                _refuse("invalid_energy_baseline", "a stored energy baseline cannot count negative energy")
        count = stored.get("pending_drop_count", 0)
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            _refuse("invalid_energy_baseline", "a stored energy baseline's drop count must be a count")
        return cls(
            register_kwh=register_kwh,
            departure_key=departure_key,
            started_at=instants["started_at"],
            last_register_kwh=numbers["last_register_kwh"],
            carried_kwh=numbers["carried_kwh"] or 0.0,
            remaining_kwh=numbers["remaining_kwh"],
            last_register_at=instants["last_register_at"],
            pending_drop_kwh=numbers["pending_drop_kwh"],
            pending_drop_at=instants["pending_drop_at"],
            pending_drop_count=count,
            delivered_kwh=numbers["delivered_kwh"],
            met_at=instants["met_at"],
            previous_register_kwh=numbers["previous_register_kwh"],
            rejected_kwh=numbers["rejected_kwh"],
            rejected_at=instants["rejected_at"],
            rejected_mark_s=numbers["rejected_mark_s"],
            charge_mark_s=numbers["charge_mark_s"],
            met_requested_kwh=numbers["met_requested_kwh"],
            register_entity=register_entity,
        )


#: The instants an energy baseline may carry, stored as ISO text.
_BASELINE_INSTANTS: Final = ("started_at", "last_register_at", "pending_drop_at", "met_at", "rejected_at")

#: The energies an energy baseline may carry beside its reference, written only when known.
_BASELINE_READINGS: Final = (
    "last_register_kwh",
    "remaining_kwh",
    "pending_drop_kwh",
    "delivered_kwh",
    "previous_register_kwh",
    "rejected_kwh",
    "rejected_mark_s",
    "charge_mark_s",
    "met_requested_kwh",
)


#: Settings a first-run default may fill in (see `planning/first_run.py`).
SUGGESTIBLE_FIELDS: Final = ("area", "phases", "amps")


@dataclass(slots=True)
class _Entry:
    settings: AutoSettings
    proposal: StoredProposal | None = None
    energy_baseline: EnergyBaseline | None = None
    #: Which settings were filled in by first-run defaults and not yet confirmed by an edit.
    suggested: tuple[str, ...] = ()
    #: The catch-up after a missed departure, while one runs or ended short (`execution/catch_up.py`).
    catch_up: CatchUp | None = None


class AutoSettingsStore:
    """The one Auto settings document for this installation, and its atomic editor.

    Every mutation is a read-modify-write of one in-memory document followed by one
    whole-file save under a single lock. `expected_revision` adds compare-and-set: an
    edit built on a stale revision is refused.
    """

    def __init__(
        self, hass: HomeAssistant, *, store: Store[dict[str, Any]] | None = None
    ) -> None:
        """The one document for this installation, and its persistence seam.

        `store` is `None` in production (HA's own `Store`); tests pass a double that can fail.
        """
        self._hass = hass
        self._store: Store[dict[str, Any]] = (
            store
            if store is not None
            else Store(hass, STORAGE_VERSION, STORAGE_KEY)
        )

        self._entries: dict[str, _Entry] = {}
        self._stored: dict[str, Any] = {}
        self._loaded = False
        self._lock = asyncio.Lock()
        # In memory but not yet in the file (`async_hold_unsaved`): the next save of any change, or
        # `async_flush`, writes it.
        self._unsaved = False
        # When each charger's settings last changed by a write, for what must stay quiet right after one.
        self._written_at: dict[str, datetime] = {}
        # The `phases` a release before 1.5 stored, per charger, until its migration takes it (`legacy_phases`).
        self._legacy_phases: dict[str, int] = {}
        # Told of every committed settings change (`add_write_listener`), after the save.
        self._write_listeners: list[Callable[[str, AutoSettings, AutoSettings], None]] = []

    def add_write_listener(
        self, listener: Callable[[str, AutoSettings, AutoSettings], None]
    ) -> Callable[[], None]:
        """`listener(entry_id, before, after)` after every committed settings change; answers its remover.

        Called on the event loop with the committed record, outside the store's lock: it may schedule a write
        but must not await one.
        """
        self._write_listeners.append(listener)

        def remove() -> None:
            if listener in self._write_listeners:
                self._write_listeners.remove(listener)

        return remove

    def last_settings_write(self, entry_id: str) -> datetime | None:
        """When this charger's settings were last changed by a write (any client), or `None`."""
        return self._written_at.get(entry_id)

    async def async_load(self) -> None:
        """Read the file once. Bad content is ignored, never fatal.

        A missing file, other schema, malformed record, missing field or invalid value each logs one
        warning and leaves that entry at its defaults. A field a later release added to a charger's settings record
        is kept and written back (`AutoSettings.from_stored`); one beside a charger's four parts and its catch-up after a
        missed departure (`catch_up`, written only while there is one) is read past and not kept.
        """
        async with self._lock:
            if self._loaded:
                return
            # Set only after the read returns, so an unreadable file leaves the store unloaded.
            raw = await self._store.async_load()
            self._loaded = True
            if raw is None:
                return

            if not isinstance(raw, dict) or raw.get("schema") not in SUPPORTED_SCHEMAS:
                _LOGGER.warning("Ignoring stored Auto settings: unsupported schema version")
                return
            self._stored = dict(raw)
            entries = raw.get("chargers")
            if not isinstance(entries, dict):
                _LOGGER.warning("Ignoring stored Auto settings: no charger records")
                return
            for entry_id, record in entries.items():
                if not isinstance(entry_id, str) or not entry_id:
                    _LOGGER.warning("Ignoring a stored Auto settings record with no entry id")
                    continue
                # A key beside these four and `catch_up` is a later release's: read past (not kept on save), never a
                # reason to drop the charger's settings when going back to this release.
                if not isinstance(record, dict):
                    _LOGGER.warning("Ignoring a malformed stored Auto settings record")
                    continue
                try:
                    settings = AutoSettings.from_stored(record.get("settings"))
                except AutoSettingsError as err:
                    _LOGGER.warning("Ignoring stored Auto settings for one charger: %s", err.code)
                    continue
                legacy = record["settings"].get("phases")
                if legacy in (1, 3) and not isinstance(legacy, bool):
                    self._legacy_phases[entry_id] = legacy
                proposal = None
                if record.get("proposal") is not None:
                    try:
                        proposal = StoredProposal.from_stored(record["proposal"])
                    except AutoSettingsError as err:
                        _LOGGER.warning("Ignoring a stored Auto proposal: %s", err.code)
                energy_baseline = None
                if record.get("energy_baseline") is not None:
                    try:
                        energy_baseline = EnergyBaseline.from_stored(record["energy_baseline"])
                    except AutoSettingsError as err:
                        _LOGGER.warning("Ignoring a stored energy baseline: %s", err.code)
                if energy_baseline is not None and energy_baseline.register_entity is None:
                    # A count from before counts named their register: its readings came from the one the charger's
                    # entry names now, before setup may replace it.
                    energy_baseline = replace(
                        energy_baseline, register_entity=configured_register_entity(self._hass, entry_id)
                    )
                stored_suggested = record.get("suggested")
                suggested: tuple[str, ...] = ()
                if isinstance(stored_suggested, list) and all(
                    item in SUGGESTIBLE_FIELDS for item in stored_suggested
                ):
                    # `phases` is no longer a first-run suggestion (the charger's wiring says it).
                    suggested = tuple(item for item in stored_suggested if item != "phases")
                catch_up = None
                if record.get("catch_up") is not None:
                    catch_up = CatchUp.from_stored(record["catch_up"])
                    if catch_up is None:
                        _LOGGER.warning("Ignoring a stored catch-up after a missed departure")
                self._entries[entry_id] = _Entry(
                    settings=settings,
                    proposal=proposal,
                    energy_baseline=energy_baseline,
                    suggested=suggested,
                    catch_up=catch_up,
                )

    def settings(self, entry_id: str) -> AutoSettings:
        """This charger's settings, or the defaults for a charger with no record.

        The defaults lack safety-critical inputs, so calculation waits until they are configured.
        """
        entry = self._entries.get(entry_id)
        return AutoSettings() if entry is None else entry.settings

    def proposal(self, entry_id: str) -> StoredProposal | None:
        entry = self._entries.get(entry_id)
        return None if entry is None else entry.proposal

    def energy_baseline(self, entry_id: str) -> EnergyBaseline | None:
        entry = self._entries.get(entry_id)
        return None if entry is None else entry.energy_baseline

    def catch_up(self, entry_id: str) -> CatchUp | None:
        """The catch-up after a missed departure saved for this charger (`execution/catch_up.py`), or `None`."""
        entry = self._entries.get(entry_id)
        return None if entry is None else entry.catch_up

    def suggested(self, entry_id: str) -> tuple[str, ...]:
        """Settings filled in by first-run defaults that no edit has confirmed yet."""
        entry = self._entries.get(entry_id)
        return () if entry is None else entry.suggested

    def entry_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._entries))

    @property
    def loaded(self) -> bool:
        return self._loaded

    async def async_update(
        self,
        entry_id: str,
        *,
        mutate: Callable[[AutoSettings], AutoSettings] | None = None,
        expected_revision: int | None = None,
        proposal: StoredProposal | None = None,
        clear_proposal: bool = False,
        energy_baseline: EnergyBaseline | None = None,
        clear_energy_baseline: bool = False,
        confirm: bool = False,
        catch_up: CatchUp | None = None,
        clear_catch_up: bool = False,
    ) -> AutoSettings:
        """The one way settings change: validate, bump the revision, save, return.

        A settings change bumps the revision; a proposal-only or baseline-only write does not.
        `expected_revision` refuses an edit built on a revision that has since moved. `confirm`
        marks the change as a person's edit, which clears the first-run `suggested` marker; system
        writes (pause expiry, proposals) leave it.
        """
        async with self._lock:
            current = self.settings(entry_id)
            if expected_revision is not None and current.revision != expected_revision:
                _refuse(
                    "revision_conflict",
                    f"settings are at revision {current.revision}, not {expected_revision}",
                )
            if mutate is None:
                updated = current
            else:
                updated = mutate(current).validated()
                updated = replace(updated, revision=current.revision + 1)
                self._written_at[entry_id] = dt_util.utcnow()
            existing = self._entries.get(entry_id)
            # A fresh record, never a mutated one (see `_async_commit`).
            entry = _Entry(
                settings=updated,
                proposal=None if existing is None else existing.proposal,
                energy_baseline=None if existing is None else existing.energy_baseline,
                catch_up=None if existing is None else existing.catch_up,
                suggested=(
                    ()
                    if existing is None or (confirm and mutate is not None)
                    else existing.suggested
                ),
            )
            if clear_proposal:
                entry.proposal = None
            elif proposal is not None:
                entry.proposal = proposal
            if clear_energy_baseline:
                entry.energy_baseline = None
            elif energy_baseline is not None:
                entry.energy_baseline = energy_baseline
            if clear_catch_up:
                entry.catch_up = None
            elif catch_up is not None:
                entry.catch_up = catch_up
            await self._async_commit(entry_id, entry)
        if mutate is not None:
            for listener in list(self._write_listeners):
                listener(entry_id, current, updated)
        return updated

    async def async_seed(
        self, entry_id: str, settings: AutoSettings, suggested: tuple[str, ...]
    ) -> bool:
        """Write first-run defaults for a charger nobody has configured, once.

        Only a charger with no record, or one never edited (revision 0), is seeded; anything a
        person has saved (even clearing a value) has a revision above zero and is never touched.
        Returns whether it wrote.
        """
        async with self._lock:
            existing = self._entries.get(entry_id)
            if existing is not None and existing.settings.revision != 0:
                return False
            if any(name not in SUGGESTIBLE_FIELDS for name in suggested):
                _refuse("unknown_field", "a first-run default names a setting it may not fill")
            seeded = replace(settings.validated(), revision=1)
            entry = _Entry(
                settings=seeded,
                proposal=None if existing is None else existing.proposal,
                energy_baseline=None if existing is None else existing.energy_baseline,
                catch_up=None if existing is None else existing.catch_up,
                suggested=tuple(suggested),
            )
            await self._async_commit(entry_id, entry)
            return True

    def legacy_phases(self, entry_id: str) -> int | None:
        """The `phases` (1 or 3) a release before 1.5 stored for this charger, until its migration takes it
        (`planning/phases.async_migrate_settings_phases`), else `None`."""
        return self._legacy_phases.get(entry_id)

    async def async_clear_legacy_phases(self, entry_id: str) -> bool:
        """Forget the `phases` a release before 1.5 stored (its meaning moved to the vehicle and the charger), and
        write the file without it.

        Not a settings edit: the revision stays, so an installed plan and its identity stand. Returns
        whether there was a value to clear.
        """
        async with self._lock:
            existing = self._entries.get(entry_id)
            if existing is None or entry_id not in self._legacy_phases:
                return False
            legacy = self._legacy_phases.pop(entry_id)
            try:
                await self._async_commit(entry_id, existing)
            except BaseException:
                self._legacy_phases[entry_id] = legacy
                raise
            return True

    async def async_suggest_area(self, entry_id: str, area_id: str) -> bool:
        """Fill in a still empty area from the catalogue, marked as suggested.

        For a charger whose first-run defaults were written while the relay could not be reached.
        Never replaces an area that is set. Returns whether it wrote.
        """
        async with self._lock:
            existing = self._entries.get(entry_id)
            if existing is None or existing.settings.area_id is not None:
                return False
            settings = replace(
                existing.settings, area_id=area_id, revision=existing.settings.revision + 1
            ).validated()
            entry = _Entry(
                settings=settings,
                proposal=existing.proposal,
                energy_baseline=existing.energy_baseline,
                catch_up=existing.catch_up,
                suggested=tuple(dict.fromkeys((*existing.suggested, "area"))),
            )
            await self._async_commit(entry_id, entry)
            return True

    async def async_remove(self, entry_id: str) -> bool:
        """Forget one charger's Auto state, and only that charger's.

        `False` when there was nothing to forget. Saves before changing memory (see `_async_commit`).
        """
        async with self._lock:
            if entry_id not in self._entries:
                return False
            candidate = {
                existing_id: entry
                for existing_id, entry in self._entries.items()
                if existing_id != entry_id
            }
            document = self._document(candidate)
            await self._store.async_save(document)
            self._entries = candidate
            self._stored = document
            self._unsaved = False
            return True

    async def async_hold_unsaved(
        self, entry_id: str, *, mutate: Callable[[AutoSettings], AutoSettings]
    ) -> AutoSettings:
        """Make a settings change the in-memory truth although it could not be saved.

        Only for a change that already happened in the world (a person's Start or Stop the charger
        executed): what reads the settings must act on it at once. The file catches up at the next save of
        any change, or `async_flush`; a restart before that loses it, as the failed save already did.
        """
        async with self._lock:
            current = self.settings(entry_id)
            updated = replace(mutate(current).validated(), revision=current.revision + 1)
            self._written_at[entry_id] = dt_util.utcnow()
            existing = self._entries.get(entry_id)
            entry = _Entry(
                settings=updated,
                proposal=None if existing is None else existing.proposal,
                energy_baseline=None if existing is None else existing.energy_baseline,
                catch_up=None if existing is None else existing.catch_up,
                suggested=() if existing is None else existing.suggested,
            )
            self._entries = {**self._entries, entry_id: entry}
            self._unsaved = True
            return updated

    @property
    def unsaved(self) -> bool:
        """Whether memory holds a change the file does not have yet (`async_hold_unsaved`)."""
        return self._unsaved

    async def async_flush(self) -> bool:
        """Write what memory holds when it is ahead of the file. Returns whether the file is current."""
        async with self._lock:
            if not self._unsaved:
                return True
            document = self._document(self._entries)
            try:
                await self._store.async_save(document)
            except Exception as err:  # noqa: BLE001 - the caller tries again
                _LOGGER.warning("Saving the Auto settings failed again: %s", type(err).__name__)
                return False
            self._stored = document
            self._unsaved = False
            return True

    async def _async_commit(self, entry_id: str, entry: _Entry) -> None:
        """Persist a candidate record, and only then make it the in-memory truth.

        A failed save leaves settings, proposal and revision as the last successful write left
        them, so the store never holds a change that would vanish at restart. The whole document
        is written each time because chargers share one file; the lock prevents lost fields.
        """
        candidate = dict(self._entries)
        candidate[entry_id] = entry
        document = self._document(candidate)
        await self._store.async_save(document)
        self._entries = candidate
        self._stored = document
        # The whole document went out, with whatever memory held ahead of the file.
        self._unsaved = False

    def _document(self, entries: dict[str, _Entry]) -> dict[str, Any]:
        """The whole stored file, from one set of records.

        Each record's settings keep a `phases` key: a 2.x release, run again after a downgrade, reads a settings record
        only with every key it knows. It is `null`, or a release before 1.5's value its migration has not taken yet.
        """
        return {
            "schema": STORAGE_VERSION,
            "chargers": {
                entry_id: {
                    "settings": {**entry.settings.as_dict(), "phases": self._legacy_phases.get(entry_id)},
                    "proposal": None if entry.proposal is None else entry.proposal.as_dict(),
                    "energy_baseline": (
                        None
                        if entry.energy_baseline is None
                        else entry.energy_baseline.as_dict()
                    ),
                    "suggested": list(entry.suggested),
                    # Only while there is one: a record without it stays as an older release wrote it.
                    **({} if entry.catch_up is None else {"catch_up": entry.catch_up.as_dict()}),
                }
                for entry_id, entry in entries.items()
            },
        }


async def async_setup_auto_settings(hass: HomeAssistant) -> AutoSettingsStore:
    """Create the one store for this installation and read it once.

    Domain-scoped: settings belong to the installation, not a charger entry. A second call
    returns the existing store; unloading an entry never touches it.
    """
    data = domain_data(hass)
    if data.auto_store is not None:
        return data.auto_store
    store = AutoSettingsStore(hass)
    # Load before publishing, so an unreadable file fails setup instead of leaving a half-loaded store.
    await store.async_load()
    data.auto_store = store
    return store
