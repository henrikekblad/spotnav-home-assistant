"""The house battery plan's shell: reads its inputs from Home Assistant, plans in the executor, keeps what the battery
really did and reviews each day the night after. The policy is pure (`plan_shadow.py`, `plan.py`).

Owned by the site's `BatteryShadow` (`runtime.py`), which calls `tick` every `runtime.TICK_S` with the battery's facts.

* **Each tick**: the quarter hour's meters (the site's net grid, the chargers' draw, the battery's power and SoC) go
  into its row (`PlanActuals`). When a quarter hour turns, the SoC read at the end of each completed hour goes into
  the site's forecast log (kind `battery`, beside the SoC the first plan expected); days that ended are reviewed.
* **Every `CHECK_S`**: whether to plan again (`plan_shadow.replan_trigger`). A plan reads the prices, the solar
  forecast and the cars' plans here, then builds and solves the plan in the executor. At most one runs at a time; a
  trigger while one runs is skipped (`skipped_busy`) and seen again at the next check.
* **Modes**: the site's mode (entry key `MODE_KEY`, Balanced when unset; no setting yet) is planned first and is the
  plan in force; the other modes are planned on the same inputs while the solve stays within `MODES_BUDGET_S`, and
  are reviewed beside it each night. The wear is the site's own (`gate.CONF_WEAR`), else the area currency's
  constant (`plan_model.WEAR_MINOR_PER_KWH`).
* **Battery limits** (`limited_params`): the plant's maximum output where its adapter reads one and it is below the
  battery's rating (the owner's Sigenergy: 13.2 kW beside 20.6/23.04 kW), and the battery's own reserve as the floor
  where one can be read; otherwise the assumed floor, said to be (`min_soc_assumed`).
* **A cold battery** (`preheat.py`, `plans/v3_sigen_preheat.md`), shadow only: the plan in force is planned on the
  whole charge power as before. Beside it, while the cells read below 10 °C, its coming charges are held to the share
  a cold battery takes (`preheat.derate_shadow`, a guess) and the energy it would miss is shown; where the battery has
  a heater SpotNav knows, the preheating it would ask for ahead of those charges is worked out
  (`preheat.shadow_request`). Both are shown as `preheat` and logged to the site's change log when they change
  (`battery_preheat`). Nothing is written.
* **The house**: the site's own forecast (`site/house_forecast.py`), whose house figure on a battery site is the
  house's whole load (`grid - car - battery` plus the sun's production from the Energy dashboard's statistics), so
  neither the battery nor the sun is counted twice; the plan takes its median without the in-day adjustment
  (`battery_house_by_hour`, `house_forecast.MEDIAN_QUANTILE`). Until the site has enough hours of the whole load the
  figure is the import less the chargers, which counts the battery, and the plan says so (`house_counts_battery`);
  a whole load without the sun's production (no solar statistics) beside a solar forecast says so too
  (`solar_in_house_history`). The plan kept its own rows of `grid - car - battery` before the site did: they are
  handed to the site once (`SiteHouseForecast.async_take_rows`) and are no forecast of their own any more.
* **The sun's correction**: the plan counts on the solar forecast as the site's correction corrects it
  (`site/solar_correction_shadow.py`) once that has learnt; the raw forecast while it learns or is off
  (`corrected_solar_wh`, shown as `inputs.solar`). The plan is itself shadow, so no charger reads it.
* **The error band and the defensive variant** (`site/forecast_band.py`, `defensive.py`): at each plan the house's
  and the sun's bands are learnt from the site's forecast log (the misses of the median the plan counts on,
  `house_kw_median`, and of the sun as the plan counts on it, corrected or raw), shown as p10/median/p90 per hour
  (`band`), and the site's mode is planned once more on the pessimistic side (the house's p90 in the dear hours, the
  sun's p10) as `defensive`: kept per quarter hour and reviewed each night beside the modes, within the same CPU
  budget, never in force. Nothing changes for the car.
* **The demand variant** (`demand_plan.py`, plan v3_power_tariff step 5): where a demand-charge part is priced this
  month (the site's soft ceiling, `site/demand_ceiling.py`) or the power level holds some hours lower than the scalar
  cap, the site's mode is planned once more with the import target and the power level as hard caps hour by hour
  (`site_hour_caps`), the soft ceiling's penalty on what raises each day's peak (the running day's from its peak so
  far, `site_peak_so_far`) and the shave action, the house at its p90 in the counted hours that may make the day's
  peak (none under an all-hours part, `demand_plan.demand_house`): `demand`, kept per
  quarter hour and reviewed each night beside the modes, within the same CPU budget, never in force (no executor
  runs a shave). Its shaves are written to the site's change log when they change
  (`battery_shave`). The night's review adds each run's demand cost where a part is priced (`demand_basis`).
* **Don't add** (`_solve_noadd`, plan power_tariff_3_1_design §3.3): where a part is priced, the site's mode is planned
  once more on the soft ceiling raised to the site's own need in each priced slot (`demand_plan.noadd_slots`: only the
  battery's own grid charge above `max(S_h, need)` is priced, nothing is shaved), the hard caps per hour and the
  running day's peak so far as the demand variant has them: `noadd`, kept and reviewed beside `unpriced` (the site's
  mode as planned without the demand charge). Where the site's don't add acts (`SiteDemandCeiling.acting`) it is the
  plan in force, planned whatever the CPU budget; else a shadow like the others.
* **The perfect plan** (`hindsight.py`): each reviewed day, while its quarter hours are kept, is planned again in
  hindsight in the executor (`_async_facit`, one run at a time): the perfect plan, each way's share of it, the
  battery's work and, where the battery reports it, the cells' temperature over the day (the recorder's statistics).
  The energy left at midnight is valued at the next day's mean buy price once it is held (published at about 13:00
  on the day itself, so usually by the night's review): until then on the day's own end value, said to be (`basis`),
  and worked out again when it is. A day under 90 % measured gets its figures and no share. A failed try waits
  `FACIT_RETRY_S`.
* **Storage**: the quarter hours, the first planned actions, the house rows, the reviews and the plan in force (so a
  restart keeps the running slot's action stable) in `spotnav.battery_plan.<entry>`. The forecast log is the site's
  (`site/house_forecast.py`), saved with its hourly refresh.

Nothing here writes to a battery, an inverter or any other device: the plan is shown in the site's diagnostics and
the debug bundle only (`battery.plan`).
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Coroutine, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from functools import partial
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from ..util import error_text
from .. import time_zones
from ..const import (
    CONF_CHARGER_ENTRY_IDS,
    CONF_MAIN_FUSE_A,
    CONF_SOLAR_FORECAST_ENTRIES,
    DOMAIN,
    SOLAR_FORECAST_OWN,
)
from ..core.electric import power_kw, site_phase_count, stored_safety_margin_a
from ..planning.demand_charge import hour_start
from ..planning.grid_voltage import stored_voltage_between_phases_v
from ..site.forecast_band import FORM_ADDITIVE, FORM_RATIO, BandView, ErrorBand, learn, pairs_from_log, view
from ..site.forecast_log import KIND_HOUSE_MEDIAN, KIND_SUN, KIND_SUN_CORRECTED
from ..site.house_forecast import BASIS_GROSS, MEDIAN_QUANTILE
from ..site.import_target import stored_import_target_kw
from ..site.solar_correction import STATUS_SHADOW as CORRECTION_LEARNT, SolarCorrection
from .defensive import NO_BAND, DefensiveInputs, defensive_inputs
from .demand_plan import ceilings_minor, demand_basis, demand_house, needed, noadd_slots, peak_so_far, shave_rows
from .executor import HEADROOM_MARGIN_A, SILENCE_GRACE_S
from .adapters import ADAPTERS
from .facts import BatteryFacts
from .preheat import derate_shadow, request_key, shadow_request
from .hindsight import BASIS_DAY, BASIS_NEXT_DAY, CellTemperature, Facit, day_refill, end_value_next_day, facit_day
from .plan import plan_mode, self_consumption
from .plan_model import (
    ACTION_EXPORT_DISCHARGE,
    ACTION_GRID_CHARGE,
    DEFAULT_MODE,
    DEFAULT_SELL_MARGIN,
    MODE_DEFS,
    MODES,
    BatteryParams,
    PlanInputError,
    PlanRequest,
    PlanSlot,
    keep_min_minor,
    mode_named,
    own_above_log_minor,
    sell_margin_minor_per_kwh,
)
from .plan_shadow import (
    BUCKET,
    EST_HOUSE_COUNTS_BATTERY,
    EST_MIN_SOC,
    EST_SOLAR_IN_HOUSE,
    FAILED,
    KEEP_MIN_MINOR,
    KIND_BATTERY,
    MODES_BEST,
    NO_FEES,
    NO_HOUSE_FORECAST,
    NO_PRICES,
    REVIEW_DAYS,
    REVIEWED,
    TRIGGER_SOC,
    VARIANT_DEFENSIVE,
    VARIANT_DEMAND,
    VARIANT_NOADD,
    VARIANT_UNPRICED,
    DayReview,
    PlanActuals,
    PlannedSlot,
    PriceSlot,
    ChargeRoom,
    TriggerMemory,
    charge_short,
    battery_params,
    bucket_start,
    build_slots,
    day_quarters,
    days_to_review,
    expected_soc_at,
    import_cap_kw,
    keep_min_gain,
    modes_basis,
    noadd_held,
    plan_view,
    planned_slots,
    price_slots,
    replan_trigger,
    review_day,
    review_totals,
    slot_at,
    soc_by_hour_end,
    usable_buckets,
)
from .review_baselines import no_battery_cost, sun_by_quarter
from .review_replay import REPLAY_BUDGET_S, ClosedLoop, ReplayInputs, day_prices, house_with_measured, wants_replay
from . import gate
from .gate import BEST_ACCEPTED, BEST_LIVE, BEST_PHASE_HOLD
from .conversion_loss import ac_kw
from .learned import COLD_C, LearnedBattery, with_learned
from .round_trip import DC_CAP, PLAN_CAP
from .stored_value import StoredValue

if TYPE_CHECKING:
    from ..site.site_capacity_controller import SiteCapacityController

_LOGGER = logging.getLogger(__name__)

STORE_VERSION: Final = 1
_SAVE_DELAY_S: Final = 60.0
#: How often the triggers are looked at (s).
CHECK_S: Final = 60.0
#: The quarter hours shown in the diagnostics beside the plan (the last day).
SHOWN_QUARTERS: Final = 96
#: Days of prices read: today and the next (the horizon ends with the last published one).
PRICE_DAYS: Final = 2
#: Days of prices before today read for the end value's refill (`plan.REFILL_DAYS` days back from the horizon's end,
#: which is tonight at the earliest).
EARLIER_PRICE_DAYS: Final = 2
#: A day whose perfect plan could not be worked out is tried again after this long (s).
FACIT_RETRY_S: Final = 3600.0
#: The battery's own way beating its perfect plan by more than this (minor units, 2 kr) is logged (`_async_facit`);
#: the same money in the area's currency (`plan_model.own_above_log_minor`).
OWN_ABOVE_LOG_MINOR: Final = own_above_log_minor("SEK")
#: The modes beside the site's own are planned only while the solve has taken at most this long (s); the ones left
#: are skipped and named (`modes_skipped`).
MODES_BUDGET_S: Final = 5.0
# The clock the modes budget is read from: wall-clock in production, replaced by tests so they do not depend on load.
budget_clock = time.monotonic
#: The best rule's cap must let at least this much more (kW) than the site's for the modes to be planned twice.
BEST_STEP_KW: Final = 0.1
#: A day counts as one SpotNav controlled the battery through when it did in at least this share of its quarter hours.
CONTROLLED_DAY_SHARE: Final = 0.9
#: A grid charge the cap held back from the plan counts as held back from this many kWh.
HELD_BACK_MIN_KWH: Final = 0.2
#: The cap a plan is planned under changes the plan only in steps of this many kW (it follows the chargers' currents).
GRID_CAP_STEP_KW: Final = 0.5
#: A rise of the cap plans again only this long (s) after the last change of its key.
GRID_CAP_RISE_S: Final = 900.0
#: The old hidden hook for a credit per exported kWh (minor units), once read from the site's entry under this key.
#: What a sold kWh earns beyond spot is now the electricity price's own figure (`sell_adjustment`, set in the card);
#: a value still under this key is moved there once (`migrate_sell_credit`) and the key removed.
SELL_CREDIT_KEY: Final = "sell_credit_minor_per_kwh"
#: The site's battery mode (`plan_model.MODES`), read from the site's entry under this key; Balanced when unset or
#: unknown. No setting offers it yet.
MODE_KEY: Final = gate.CONF_MODE
#: Estimate markers of the modes: the mode key held something unknown; the currency has no wear figure.
EST_MODE_UNKNOWN: Final = "battery_mode_unknown"
EST_WEAR_CURRENCY: Final = "wear_currency_unknown"

STATUS_WAITING: Final = "waiting"
STATUS_PLANNED: Final = "planned"
STATUS_NO_PLAN: Final = "no_plan"
#: The defensive variant left out for the CPU budget.
DEFENSIVE_SKIPPED: Final = "skipped"
#: The demand variant not planned: no part priced and no hour held below the scalar cap.
DEMAND_NOT_NEEDED: Final = "not_needed"
#: The plan's house: the site's forecast of the house's whole load, or (until the site has enough of its hours) of the
#: import less the chargers, which counts the battery.
HOUSE_GROSS: Final = "site_gross"
HOUSE_SITE: Final = "site_forecast"
#: What the whole load's hours are: with the sun's production added back, or net of the sun (no solar statistics).
ROWS_GROSS: Final = "gross"
ROWS_NET: Final = "net_of_sun"
#: What the plan's sun is: the forecast as the site's solar correction corrects it, or the forecast as read (the
#: correction still learning, off on a curtailed site, or no forecast).
SOLAR_CORRECTED: Final = "corrected"
SOLAR_RAW: Final = "raw"
#: The plan's house forecast: the profile's median without the in-day adjustment, made by the site
#: (`site/house_forecast.py`, where the backtest behind it is told).
HOUSE_QUANTILE: Final = MEDIAN_QUANTILE


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.battery_plan.{entry_id}"


def corrected_solar_wh(
    raw_wh: dict[datetime, float],
    correction: SolarCorrection,
    *,
    observed_max_kwh: float | None,
    array_kwp: float | None,
) -> tuple[dict[datetime, float], str]:
    """The solar forecast the plan counts on (Wh per UTC hour): [raw_wh] corrected by the site's correction
    (`site/solar_correction.py`) once it has learnt (`STATUS_SHADOW`), with its caps; as read while it learns or is
    off on a curtailed site. With which of the two it is.

    The backtest (`scripts/forecast_gap_backtest.py`, 2026-11-13): on the owner's site the raw Solcast p50 was
    optimistic, and the corrected forecast brought the plan within a few kronor a month of perfect sun."""
    if correction.status != CORRECTION_LEARNT:
        return raw_wh, SOLAR_RAW
    kwh = correction.correct(
        {start: wh / 1000.0 for start, wh in raw_wh.items()}, observed_max_kwh=observed_max_kwh, array_kwp=array_kwp
    )
    return {start: value * 1000.0 for start, value in kwh.items()}, SOLAR_CORRECTED


def limited_params(
    params: BatteryParams | None, reason: str | None, estimates: tuple[str, ...], facts: BatteryFacts
) -> tuple[BatteryParams | None, str | None, tuple[str, ...]]:
    """`plan_shadow.battery_params`' answer with what the battery's adapter reads of its limits: the plant's
    maximum when it is below the rating (`BatteryFacts.max_charge_kw`), and the battery's own reserve as the floor in
    place of the assumed one (which is then no estimate). A reserve at or above the ceiling is left out."""
    if params is None:
        return params, reason, estimates
    estimates = (*estimates, *(code for code in facts.estimates if code not in estimates))
    charge, discharge = facts.max_charge_kw, facts.max_discharge_kw
    params = replace(
        params,
        max_charge_kw=params.max_charge_kw if charge is None else max(0.0, min(params.max_charge_kw, charge)),
        max_discharge_kw=(
            params.max_discharge_kw if discharge is None else max(0.0, min(params.max_discharge_kw, discharge))
        ),
    )
    reserve = facts.reserve_soc_pct
    if reserve is not None and 0.0 <= reserve < params.max_soc_pct:
        params = replace(params, min_soc_pct=reserve)
        estimates = tuple(code for code in estimates if code != EST_MIN_SOC)
    return params, reason, estimates


def site_price_source_of(hass: HomeAssistant, site: SiteCapacityController) -> Any:
    """The site's electricity price entry (`pricing/price_source.site_price_source`), or `None`."""
    from ..pricing.price_source import site_price_source  # noqa: PLC0415 - it imports the planner

    return site_price_source(hass, site.entry_id)


def migrate_sell_credit(hass: HomeAssistant, site_entry_id: str) -> bool:
    """Move a value under the old hook `SELL_CREDIT_KEY` in the site's entry to its electricity price's
    `sell_adjustment`, on with that figure, and remove the key. A price whose figure is already set keeps its own; a
    value that is no finite number is dropped. Nothing happens while the site has no electricity price entry (the key
    waits for one). Whether the site's entry was changed."""
    from ..planning.auto_settings import FiscalOverride, GridTariff  # noqa: PLC0415
    from ..pricing.price_source import async_write_price_entry, site_price_source  # noqa: PLC0415

    site = hass.config_entries.async_get_entry(site_entry_id)
    if site is None or SELL_CREDIT_KEY not in site.data:
        return False
    source = site_price_source(hass, site_entry_id)
    price_entry = None if source is None or source.entry_id is None else hass.config_entries.async_get_entry(
        source.entry_id
    )
    if source is None or price_entry is None:
        return False
    value = site.data[SELL_CREDIT_KEY]
    usable = not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value != 0
    tariff = source.overrides.grid_tariff or GridTariff()
    if usable and tariff.sell_adjustment == FiscalOverride():
        moved = replace(tariff, sell_adjustment=FiscalOverride(enabled=True, value=float(value)))
        async_write_price_entry(hass, price_entry, replace(source.overrides, grid_tariff=moved))
        _LOGGER.info("SpotNav moved the site's credit per sold kWh (%s) to its electricity price", value)
    hass.config_entries.async_update_entry(
        site, data={key: item for key, item in site.data.items() if key != SELL_CREDIT_KEY}
    )
    return True


def price_days(hass: HomeAssistant, source: Any, now: datetime, days: int = PRICE_DAYS) -> list[Any]:
    """The price documents of today and the next `days - 1` days in the source's area zone, as held now (nothing is
    fetched); none without a source or an area. A plan's: a day not published yet is read from its provisional
    prices where the provider has them (a tariff known in advance, `providers/octopus.py`), marked `provisional`."""
    from ..runtime import domain_data  # noqa: PLC0415

    repository = domain_data(hass).price_repository
    if repository is None or source is None or source.area is None:
        return []
    today = now.astimezone(time_zones.require_zone(source.area.tz)).date()
    documents = []
    for offset in range(days):
        document = repository.day_snapshot(source.area_id, today + timedelta(days=offset), provisional=True).document
        if document is not None:
            documents.append(document)
    return documents


PROVISIONAL_SOURCE = "repeat_today"


def provisional_span(documents: list[Any]) -> tuple[date, dict[str, str]] | None:
    """Where the plan's prices are provisional: the first provisional day and `{from, until, source}` over the
    slots built from the provisional files (UTC instants); `None` when every day is a published one."""
    pieces = [piece for doc in documents for piece in doc.pieces() if piece.provisional]
    if not pieces:
        return None
    first = min(pieces, key=lambda piece: piece.start_instant)
    span = {
        "from": first.start_instant.isoformat(),
        "until": max(piece.covers_until_instant for piece in pieces).isoformat(),
        "source": PROVISIONAL_SOURCE,
    }
    return first.day, span


def site_car_windows(
    hass: HomeAssistant, site: SiteCapacityController, exclude: str | None = None
) -> list[tuple[datetime, datetime, float]]:
    """The site's chargers' installed plans: `(start, end, kW)` per window; all but `exclude`'s when one is named.
    A charger whose car is known to be unplugged (`car_known_unplugged`) adds none: its plan draws nothing until a car
    is plugged in, and the plug-in changes these windows, which every reader takes as a reason to plan again (the
    battery plan within `CHECK_S`, its `inputs_key`). Nor does one whose plan is done for the plug-in
    (`car_plan_done`): the car stopped taking its charge by itself and no window starts it again. That ends as soon
    as the car draws, a level read shows room, the need changes or a person presses Start, and the windows come back
    then, a change the readers plan again for in the same way. Planned windows only: the fuse guard caps on what the
    meters measure, whatever is planned here."""
    from ..runtime import controller_for  # noqa: PLC0415 - the charger side imports the site

    windows: list[tuple[datetime, datetime, float]] = []
    volts = stored_voltage_between_phases_v(site.config)
    for charger_entry_id in site.config.get(CONF_CHARGER_ENTRY_IDS) or []:
        if charger_entry_id == exclude:
            continue
        charger = controller_for(hass, charger_entry_id)
        if charger is None or car_known_unplugged(charger) or car_plan_done(charger):
            continue
        windows.extend(plan_windows(getattr(charger, "plan", None), volts))
    return windows


def car_known_unplugged(charger: Any) -> bool:
    """Whether the charger's car is known to be unplugged: its adapter's `vehicle_connected` (the charger's own
    reading, or the car's plug sensor where it stands in) says `False`. A charger that cannot say (`None`: a plain
    switch, an unreadable or unsure status) counts as plugged in, the safe side for the fuse and the plans."""
    reader = getattr(getattr(charger, "adapter", None), "vehicle_connected", None)
    return callable(reader) and reader() is False


def car_plan_done(charger: Any) -> bool:
    """Whether the charger's plan is done for the plug-in (`ChargingController.car_ended_done`): the car stopped taking
    the plan's charge by itself and is not drawing now. Decided again at every read: a car that draws, a level read
    that shows room, another need or a person's Start makes it `None` again. A charger that cannot say counts as
    not done, the safe side for the plans."""
    return getattr(charger, "car_ended_done", None) is not None


def plan_windows(plan: Any, volts: float | None) -> list[tuple[datetime, datetime, float]]:
    """A charger's installed plan as `(start, end, kW)` windows: its power, else its current on its phases; none
    without a plan or with one that cannot be read."""
    if plan is None:
        return []
    kw = plan.power_kw if plan.power_kw else power_kw(plan.amps, plan.phases, volts)
    try:
        return [(start, end, float(kw)) for start, end in plan.windows]
    except (TypeError, ValueError):
        return []


def site_export_cap_kw(site: SiteCapacityController) -> float | None:
    """The most a single-phase site may export in the plan (kW): its one phase at the main fuse less the larger of
    the site's safety margin and the margin control keeps on the export side (`gate.export_discharge_cap_kw`), so a
    sale is never planned above what one phase carries. `None` (no bound, as before) on a three-phase site, where
    the battery's own rating is what bounds a sale, and where no fuse is set."""
    config = site.config
    site_phases = getattr(site, "site_phases", None)
    phases = len(site_phases) if isinstance(site_phases, tuple) and site_phases else site_phase_count(config)
    if phases != 1:
        return None
    return import_cap_kw(
        config.get(CONF_MAIN_FUSE_A),
        max(stored_safety_margin_a(config), HEADROOM_MARGIN_A),
        stored_voltage_between_phases_v(config),
        None,
        phases=1,
    )


def site_import_cap_kw(hass: HomeAssistant, site: SiteCapacityController) -> float | None:
    """The most the site may import (kW, `plan_shadow.import_cap_kw`): the main fuse less its margin on the site's
    phases (one on a single-phase site, `SiteCapacityController.site_phases`), and the import target's held level
    where one is set."""
    entry = hass.config_entries.async_get_entry(site.entry_id)
    config = site.config
    site_phases = getattr(site, "site_phases", None)
    return import_cap_kw(
        config.get(CONF_MAIN_FUSE_A),
        stored_safety_margin_a(config),
        stored_voltage_between_phases_v(config),
        stored_import_target_kw(config if entry is None else entry.data),
        phases=len(site_phases) if isinstance(site_phases, tuple) and site_phases else site_phase_count(config),
    )


def site_charge_room(
    hass: HomeAssistant, site: SiteCapacityController, margin_a: float, now: datetime
) -> ChargeRoom | None:
    """What the fuse guard lets a grid charge fill (`plan_shadow.ChargeRoom`): the main fuse less the site's safety
    margin and the guard's charge margin `margin_a` (`BatteryControl.charge_margin_a`, which the live clamp keeps
    below the headroom, itself the fuse less the site's margin), on the site's phases, and the tightest phase's share
    of the house's current (`tight_house_share`). `None` without a usable fuse."""
    config = site.config
    site_phases = getattr(site, "site_phases", None)
    phases = len(site_phases) if isinstance(site_phases, tuple) and site_phases else site_phase_count(config)
    cap = import_cap_kw(
        config.get(CONF_MAIN_FUSE_A), stored_safety_margin_a(config) + margin_a,
        stored_voltage_between_phases_v(config), None, phases=1 if phases == 1 else 3,
    )
    if cap is None:
        return None
    if phases == 1:
        return ChargeRoom(cap)
    share, basis = tight_house_share(site, now)
    return ChargeRoom(cap, share, basis)


def tight_house_share(site: SiteCapacityController, now: datetime) -> tuple[float, str]:
    """The tightest phase's share of the house's own current (at least 1/3) and its basis: the house's learned
    per-phase peaks where they are usable (`site/phase_peaks.py` `Learned.phase_peaks`, `learned_peaks`), else the
    house's split read now (`house_phase`, `live`), else balanced."""
    from ..site.phase_peaks import house_phase, read_site  # noqa: PLC0415 - the site side imports this module

    peaks = getattr(site, "phase_peaks", None)
    if peaks is not None:
        try:
            learned = peaks.learned(now.timestamp()).phase_peaks()
        except Exception:  # noqa: BLE001 - without them the split now
            _LOGGER.debug("tight_house_share: ignored failure (the split now)", exc_info=True)
            learned = None
        share = _share(list(learned.values()) if learned else None)
        if share is not None:
            return share, "learned_peaks"
    try:
        house = house_phase(read_site(site, now.timestamp()))[0]
    except Exception:  # noqa: BLE001 - balanced
        _LOGGER.debug("tight_house_share: ignored failure (balanced)", exc_info=True)
        house = None
    share = _share(list(house) if house is not None else None)
    return (share, "live") if share is not None else (1.0 / 3.0, "balanced")


def _share(values: list[float] | None) -> float | None:
    """The largest of three currents as a share of their sum (at least 1/3), `None` when not three positive finite
    values with a sum of at least 1 A (a house next to idle says nothing of its split)."""
    if not values or len(values) != 3 or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in values):
        return None
    parts = [max(float(v), 0.0) for v in values]
    total = sum(parts)
    if total < 1.0:
        return None
    return max(max(parts) / total, 1.0 / 3.0)


#: The hours ahead the hard caps per hour are worked out for (the plan's horizon is at most two days).
HOUR_CAPS_H: Final = 50


def site_hour_caps(hass: HomeAssistant, site: SiteCapacityController, now: datetime) -> dict[datetime, float]:
    """Per local hour from the running one (`HOUR_CAPS_H` of them): the level the import target's hold keeps it under
    as a plan counts on it (`SiteCapacityController.plan_hold_kw_at`: the target, no more than the power level in its
    hours, the level alone without a target), less the hold's margin. Hours nothing holds are left out; the main fuse
    stays the scalar cap's (`site_import_cap_kw`)."""
    from ..pricing.price_source import site_power_level  # noqa: PLC0415 - it imports the planner
    from ..site.import_target import held_level_kw  # noqa: PLC0415

    entry = hass.config_entries.async_get_entry(site.entry_id)
    target = stored_import_target_kw(site.config if entry is None else entry.data)
    level = site_power_level(hass, site.entry_id)
    if target is None and level is None:
        return {}
    first = hour_start(now, site.demand.tracker.tz)
    caps: dict[datetime, float] = {}
    for offset in range(HOUR_CAPS_H):
        start = first + timedelta(hours=offset)
        hold = site.plan_hold_kw_at(start, target, level)
        if hold is not None and hold > 0:
            caps[start] = held_level_kw(hold)
    return caps


def site_ceilings(site: SiteCapacityController) -> dict[datetime, tuple[float, float, date | None]]:
    """The site's soft ceiling per hour as the plan takes it (`demand_plan.ceilings_minor`); none while it has none."""
    state = getattr(getattr(site, "demand_ceiling", None), "state", None)
    return ceilings_minor(None if state is None else state.hours)


def site_peak_so_far(site: SiteCapacityController, now: datetime) -> float | None:
    """The running day's highest counted hour so far under the site's priced parts (`demand_plan.peak_so_far`)."""
    state = getattr(getattr(site, "demand_ceiling", None), "state", None)
    if state is None:
        return None
    return peak_so_far(state.parts, now, site.demand.tracker.tz)


class _NoPlan(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def learn_bands(
    now: datetime,
    tz: str,
    house_pairs: list[tuple[datetime, float, float]],
    sun_pairs: list[tuple[datetime, float, float]],
    holidays: frozenset[date] | None,
) -> tuple[ErrorBand | None, ErrorBand | None]:
    """The house's and the sun's error bands from their logged misses (`site/forecast_band.py`)."""
    return (
        learn(house_pairs, now, tz, FORM_ADDITIVE, holidays=holidays),
        learn(sun_pairs, now, tz, FORM_RATIO),
    )


def earlier_prices(
    prices: Sequence[PriceSlot], before: Sequence[PriceSlot], first: datetime
) -> tuple[tuple[datetime, datetime, float], ...]:
    """The buy prices before the plan's first slot ([first]) as `PlanRequest.earlier_prices` wants them: the days
    [before] the prices read, then the passed part of [prices] (the running price cut at [first])."""
    return tuple((p.start, min(p.end, first), p.buy) for p in (*before, *prices) if p.start < first)


class Solved(NamedTuple):
    """The executor's answer: each mode's plan, the modes skipped, the slots, what was assumed, the bands and the
    defensive variant (its inputs, slots and plan; `None` when not planned)."""

    plans: dict[str, Any]
    skipped: tuple[str, ...]
    slots: tuple[PlanSlot, ...]
    estimates: tuple[str, ...]
    house_band: ErrorBand | None = None
    sun_band: ErrorBand | None = None
    defensive_inputs: DefensiveInputs | None = None
    defensive_slots: tuple[PlanSlot, ...] = ()
    defensive: Any = None
    demand_slots: tuple[PlanSlot, ...] = ()
    demand: Any = None
    #: Don't add (`_solve_noadd`): its slots and plan; `None` where no part is priced.
    noadd_slots: tuple[PlanSlot, ...] = ()
    noadd: Any = None
    #: The grid charge the cap held back from the plan in force: `(kWh, first start)`; `None` when it held none back.
    grid_held: tuple[float, datetime] | None = None
    #: Each planning mode planned again under the best grid charge rule (`_solve_best`), where that rule lets more grid
    #: charge than the site's cap; empty where the site's cap is that rule already. `best_skipped`: the modes the CPU
    #: budget left out, for which the plan in force's series stands in.
    best: dict[str, Any] = {}
    best_skipped: tuple[str, ...] = ()


def _solve_demand(
    solved: Solved,
    now: datetime,
    tz: str,
    prices: Sequence[PriceSlot],
    house: dict[datetime, float],
    solar_wh: dict[datetime, float] | None,
    car_windows: list[tuple[datetime, datetime, float]],
    cap_kw: float | None,
    params: BatteryParams,
    soc_pct: float,
    mode: str,
    wear: float,
    keep: tuple[str, float] | None,
    sell_margin: float,
    hour_caps: dict[datetime, float] | None,
    ceilings: dict[datetime, tuple[float, float, date | None]] | None,
    started: float,
    peak_now: float | None = None,
    grid_charge_cap_kw: float | None = None,
    before: Sequence[PriceSlot] = (),
    export_cap_kw: float | None = None,
    charge_room: ChargeRoom | None = None,
    keep_min: float = KEEP_MIN_MINOR,
) -> Solved:
    """[solved] with the demand variant (see the module) where it would plan anything the plan in force does not and
    the CPU budget allows; skipped and named otherwise."""
    if not needed(ceilings or {}, hour_caps, cap_kw):
        return solved
    if budget_clock() - started > MODES_BUDGET_S:
        return solved._replace(skipped=(*solved.skipped, VARIANT_DEMAND))
    planned_house = demand_house(house, solved.house_band, ceilings or {}, tz)
    slots, _more = build_slots(
        now, prices, planned_house, solar_wh, car_windows, cap_kw, tz, hour_caps=hour_caps, ceilings=ceilings,
        grid_charge_cap_kw=grid_charge_cap_kw, export_cap_kw=export_cap_kw, charge_room=charge_room,
    )
    if not slots:
        return solved
    request = PlanRequest(
        slots=slots, battery=params, soc_now_pct=min(100.0, max(0.0, soc_pct)), peak_now_kw=peak_now,
        earlier_prices=earlier_prices(prices, before, slots[0].start),
    )
    baseline = self_consumption(request)
    plan = plan_mode(
        request,
        MODE_DEFS[mode],
        wear,
        sell_margin=sell_margin,
        keep=keep,
        keep_min_gain=keep_min_gain(baseline.cost, sum(slot.hours for slot in slots), keep_min),
        baseline=baseline,
    )
    return solved._replace(demand_slots=slots, demand=plan)


def _solve_noadd(
    solved: Solved,
    now: datetime,
    tz: str,
    prices: Sequence[PriceSlot],
    house: dict[datetime, float],
    solar_wh: dict[datetime, float] | None,
    car_windows: list[tuple[datetime, datetime, float]],
    cap_kw: float | None,
    params: BatteryParams,
    soc_pct: float,
    mode: str,
    wear: float,
    keep: tuple[str, float] | None,
    sell_margin: float,
    hour_caps: dict[datetime, float] | None,
    ceilings: dict[datetime, tuple[float, float, date | None]] | None,
    started: float,
    peak_now: float | None = None,
    grid_charge_cap_kw: float | None = None,
    before: Sequence[PriceSlot] = (),
    export_cap_kw: float | None = None,
    charge_room: ChargeRoom | None = None,
    keep_min: float = KEEP_MIN_MINOR,
    in_force: bool = False,
) -> Solved:
    """[solved] with don't add (see the module) where a part is priced and the site's mode plans; skipped for the CPU
    budget only while it is a shadow ([in_force]: it is the plan in force)."""
    if not ceilings or not MODE_DEFS[mode].plans:
        return solved
    if not in_force and budget_clock() - started > MODES_BUDGET_S:
        return solved._replace(skipped=(*solved.skipped, VARIANT_NOADD))
    slots, _more = build_slots(
        now, prices, house, solar_wh, car_windows, cap_kw, tz, hour_caps=hour_caps, ceilings=ceilings,
        grid_charge_cap_kw=grid_charge_cap_kw, export_cap_kw=export_cap_kw, charge_room=charge_room,
    )
    if not slots:
        return solved
    slots = noadd_slots(slots)
    request = PlanRequest(
        slots=slots, battery=params, soc_now_pct=min(100.0, max(0.0, soc_pct)), peak_now_kw=peak_now,
        earlier_prices=earlier_prices(prices, before, slots[0].start),
    )
    baseline = self_consumption(request)
    plan = plan_mode(
        request,
        MODE_DEFS[mode],
        wear,
        sell_margin=sell_margin,
        keep=keep,
        keep_min_gain=keep_min_gain(baseline.cost, sum(slot.hours for slot in slots), keep_min),
        baseline=baseline,
    )
    return solved._replace(noadd_slots=slots, noadd=plan)


def _solve(
    now: datetime,
    tz: str,
    prices: Sequence[PriceSlot],
    house: dict[datetime, float],
    solar_wh: dict[datetime, float] | None,
    car_windows: list[tuple[datetime, datetime, float]],
    cap_kw: float | None,
    params: BatteryParams,
    soc_pct: float,
    mode: str,
    wear: float,
    keeps: dict[str, tuple[str, float] | None],
    misses: tuple[list[tuple[datetime, float, float]], list[tuple[datetime, float, float]], frozenset[date] | None]
    | None = None,
    sell_margin: float = DEFAULT_SELL_MARGIN,
    hour_caps: dict[datetime, float] | None = None,
    ceilings: dict[datetime, tuple[float, float, date | None]] | None = None,
    peak_now: float | None = None,
    grid_charge_cap_kw: float | None = None,
    before: Sequence[PriceSlot] = (),
    export_cap_kw: float | None = None,
    charge_room: ChargeRoom | None = None,
    keep_min: float = KEEP_MIN_MINOR,
    best: tuple[float | None, dict[str, tuple[str, float] | None]] | None = None,
    noadd_in_force: bool = False,
) -> Solved:
    """The executor's part: the slots, and each mode's plan, the site's [mode] first; then, from the logged
    [misses] (house, sun, holidays), the error bands and the defensive variant; then the demand variant from
    [hour_caps] and [ceilings] (`_solve_demand`). What is left when the solve took longer than `MODES_BUDGET_S` is
    skipped and named. [before] is the prices of the days before [prices], for the end value's refill
    (`plan.default_end_value`). [export_cap_kw] is the most the site may export in every variant
    (`site_export_cap_kw`). [keep_min] is the least gain that changes a running slot's action in the area's currency
    (`plan_model.keep_min_minor`). [best] is `(the best rule's cap, each mode's keep under it)` where that rule lets
    more grid charge than [grid_charge_cap_kw] (`_solve_best`), `None` where it does not."""
    started = budget_clock()
    solved = _solve_modes(
        now, tz, prices, house, solar_wh, car_windows, cap_kw, params, soc_pct, mode, wear, keeps, misses,
        sell_margin, started, grid_charge_cap_kw, before, export_cap_kw, charge_room, keep_min=keep_min,
    )
    earlier = earlier_prices(prices, before, solved.slots[0].start)
    # Before the demand variant: where it is the plan in force, never left to what the CPU budget leaves.
    solved = _solve_noadd(
        solved, now, tz, prices, house, solar_wh, car_windows, cap_kw, params, soc_pct, mode, wear,
        keeps.get(VARIANT_NOADD), sell_margin, hour_caps, ceilings, started, peak_now, grid_charge_cap_kw, before,
        export_cap_kw, charge_room, keep_min=keep_min, in_force=noadd_in_force,
    )
    solved = _solve_demand(
        solved, now, tz, prices, house, solar_wh, car_windows, cap_kw, params, soc_pct, mode, wear,
        keeps.get(VARIANT_DEMAND), sell_margin, hour_caps, ceilings, started, peak_now, grid_charge_cap_kw, before,
        export_cap_kw, charge_room, keep_min=keep_min,
    )
    # After the demand variant, so the comparison's best plans never take its share of the CPU budget.
    if best is not None:
        solved = _solve_best(solved, best[0], best[1], params, soc_pct, mode, wear, sell_margin, started, earlier, keep_min)
    # Last, so the what-if never takes the demand variant's share of the CPU budget.
    # The best plan of the site's mode is that plan without the cap where the best rule has none and it kept the same.
    free = (
        solved.best.get(mode)
        if best is not None and best[0] is None and best[1].get(mode) == keeps.get(mode)
        else None
    )
    held = _grid_held(
        solved, params, soc_pct, mode, wear, keeps.get(mode), sell_margin, grid_charge_cap_kw, started, earlier,
        keep_min=keep_min, without=free,
    )
    return solved if held is None else solved._replace(grid_held=held)


def _grid_charge_kwh(decisions: Sequence[Any]) -> float:
    """The energy (kWh) a plan charges in its grid-charge slots, the sun's part of it included (the same measure for
    the capped and the uncapped plan, so their difference is what the cap held back)."""
    return sum(max(0.0, d.battery_kw) * (d.end - d.start).total_seconds() / 3600.0 for d in decisions
               if d.action == ACTION_GRID_CHARGE)


def _plan_on(
    slots: tuple[PlanSlot, ...], params: BatteryParams, soc_pct: float, mode: str, wear: float,
    keep: tuple[str, float] | None, sell_margin: float, earlier: tuple[tuple[datetime, datetime, float], ...],
    keep_min: float,
) -> Any:
    """[mode] planned on [slots] (a variant of the plan's own slots, such as another grid charge cap)."""
    request = PlanRequest(
        slots=slots, battery=params, soc_now_pct=min(100.0, max(0.0, soc_pct)), earlier_prices=earlier
    )
    baseline = self_consumption(request)
    return plan_mode(
        request, MODE_DEFS[mode], wear, sell_margin=sell_margin, keep=keep,
        keep_min_gain=keep_min_gain(baseline.cost, sum(slot.hours for slot in slots), keep_min), baseline=baseline,
    )


def best_binds(grid_charge_cap_kw: float | None, best_kw: float | None, max_charge_kw: float) -> bool:
    """Whether the site's grid charge cap holds a charge back that the best rule's cap ([best_kw], `None`: none) would
    let: only then are the modes planned twice (`_solve_best`)."""
    if grid_charge_cap_kw is None or grid_charge_cap_kw >= max_charge_kw:
        return False
    return best_kw is None or best_kw > grid_charge_cap_kw + BEST_STEP_KW


def _solve_best(
    solved: Solved, best_kw: float | None, keeps: dict[str, tuple[str, float] | None], params: BatteryParams,
    soc_pct: float, mode: str, wear: float, sell_margin: float, started: float,
    earlier: tuple[tuple[datetime, datetime, float], ...], keep_min: float,
) -> Solved:
    """Each planning mode planned (`solved.plans`) again on the same slots under the best grid charge rule's cap
    [best_kw] (`BatteryControl.best_grid_charge_cap`; `None`: no such cap), the live charge room and the export cap
    kept: the series the night's review and the perfect plan replay for the comparison rows. The site's mode first;
    one the CPU budget (`MODES_BUDGET_S`) leaves out is named in `best_skipped`, and the plan in force's series stands
    in for it. Never in force."""
    slots = tuple(replace(slot, grid_charge_cap_kw=best_kw) for slot in solved.slots)
    best: dict[str, Any] = {}
    skipped: list[str] = []
    for name in (mode, *(other for other in solved.plans if other != mode)):
        if name not in solved.plans or not MODE_DEFS[name].plans:
            continue
        if budget_clock() - started > MODES_BUDGET_S:
            skipped.append(name)
            continue
        best[name] = _plan_on(slots, params, soc_pct, name, wear, keeps.get(name), sell_margin, earlier, keep_min)
    return solved._replace(best=best, best_skipped=tuple(skipped))


def _grid_held(
    solved: Solved, params: BatteryParams, soc_pct: float, mode: str, wear: float, keep: tuple[str, float] | None,
    sell_margin: float, grid_charge_cap_kw: float | None, started: float,
    earlier: tuple[tuple[datetime, datetime, float], ...] = (), keep_min: float = KEEP_MIN_MINOR,
    without: Any = None,
) -> tuple[float, datetime] | None:
    """What the grid charge cap held back from the plan in force: the plan again on the same slots without the cap
    (only where a cap is below the battery's rated charge, and the CPU budget allows), and the grid charge it has that
    the capped plan has not, `(kWh, the first slot's start)`. `None` when the cap held nothing back. [without]: that
    plan made already (the site's mode's best plan where the best rule has no cap), reused rather than solved again."""
    plan = solved.plans.get(mode)
    if (
        grid_charge_cap_kw is None or plan is None or grid_charge_cap_kw >= params.max_charge_kw
        or not MODE_DEFS[mode].plans
    ):
        return None
    if without is None:
        if budget_clock() - started > MODES_BUDGET_S:
            return None
        free = tuple(replace(slot, grid_charge_cap_kw=None) for slot in solved.slots)
        without = _plan_on(free, params, soc_pct, mode, wear, keep, sell_margin, earlier, keep_min)
    extra = _grid_charge_kwh(without.plan.decisions) - _grid_charge_kwh(plan.plan.decisions)
    if extra < HELD_BACK_MIN_KWH:
        return None
    first = next((d.start for d, c in zip(without.plan.decisions, plan.plan.decisions)
                  if d.action == ACTION_GRID_CHARGE and d.battery_kw > c.battery_kw + 0.05), solved.slots[0].start)
    return extra, first


def _solve_modes(
    now: datetime,
    tz: str,
    prices: Sequence[PriceSlot],
    house: dict[datetime, float],
    solar_wh: dict[datetime, float] | None,
    car_windows: list[tuple[datetime, datetime, float]],
    cap_kw: float | None,
    params: BatteryParams,
    soc_pct: float,
    mode: str,
    wear: float,
    keeps: dict[str, tuple[str, float] | None],
    misses: tuple[list[tuple[datetime, float, float]], list[tuple[datetime, float, float]], frozenset[date] | None]
    | None,
    sell_margin: float,
    started: float,
    grid_charge_cap_kw: float | None = None,
    before: Sequence[PriceSlot] = (),
    export_cap_kw: float | None = None,
    charge_room: ChargeRoom | None = None,
    keep_min: float = KEEP_MIN_MINOR,
) -> Solved:
    """The modes and the defensive variant (see `_solve`)."""
    if not house:
        raise _NoPlan(NO_HOUSE_FORECAST)
    slots, estimates = build_slots(
        now, prices, house, solar_wh, car_windows, cap_kw, tz, grid_charge_cap_kw=grid_charge_cap_kw,
        export_cap_kw=export_cap_kw, charge_room=charge_room,
    )
    if not slots:
        raise _NoPlan(NO_HOUSE_FORECAST if prices else NO_PRICES)
    earlier = earlier_prices(prices, before, slots[0].start)
    request = PlanRequest(
        slots=slots, battery=params, soc_now_pct=min(100.0, max(0.0, soc_pct)), earlier_prices=earlier
    )
    hours = sum(slot.hours for slot in slots)
    baseline = self_consumption(request)
    threshold = keep_min_gain(baseline.cost, hours, keep_min)
    plans: dict[str, Any] = {}
    skipped: list[str] = []
    for name in (mode, *(other for other in MODES if other != mode)):
        # Self-consumption costs nothing (it is the baseline): never skipped.
        if plans and MODE_DEFS[name].plans and budget_clock() - started > MODES_BUDGET_S:
            skipped.append(name)
            continue
        plans[name] = plan_mode(
            request, MODE_DEFS[name], wear, sell_margin=sell_margin, keep=keeps.get(name), keep_min_gain=threshold,
            baseline=baseline,
        )
    if misses is None:
        return Solved(plans, tuple(skipped), slots, estimates)
    house_band, sun_band = learn_bands(now, tz, *misses)
    inputs = defensive_inputs(house, solar_wh, house_band, sun_band, prices, now, tz)
    if inputs is None:
        return Solved(plans, tuple(skipped), slots, estimates, house_band, sun_band)
    if budget_clock() - started > MODES_BUDGET_S:
        return Solved(plans, (*skipped, VARIANT_DEFENSIVE), slots, estimates, house_band, sun_band, inputs)
    guarded, _more = build_slots(
        now, prices, inputs.house_by_hour, inputs.solar_wh_by_hour, car_windows, cap_kw, tz,
        grid_charge_cap_kw=grid_charge_cap_kw, export_cap_kw=export_cap_kw, charge_room=charge_room,
    )
    if not guarded:
        return Solved(plans, tuple(skipped), slots, estimates, house_band, sun_band, inputs)
    request = PlanRequest(
        slots=guarded, battery=params, soc_now_pct=min(100.0, max(0.0, soc_pct)), earlier_prices=earlier
    )
    baseline = self_consumption(request)
    defensive = plan_mode(
        request,
        MODE_DEFS[mode],
        wear,
        sell_margin=sell_margin,
        keep=keeps.get(VARIANT_DEFENSIVE),
        keep_min_gain=keep_min_gain(baseline.cost, sum(slot.hours for slot in guarded), keep_min),
        baseline=baseline,
    )
    return Solved(plans, tuple(skipped), slots, estimates, house_band, sun_band, inputs, guarded, defensive)


def _mode_view(plan: Any, slots: Sequence[PlanSlot]) -> dict[str, Any]:
    """A mode beside the site's in the diagnostics: the whole view for a mode that plans, the totals alone for
    Self-consumption (its slots are every view's baseline already)."""
    if plan.plan is not plan.baseline:
        return plan_view(plan, slots)
    return {
        "cost": round(plan.baseline.cost, 2),
        "end_soc_pct": round(plan.baseline.end_soc_pct, 1),
        "savings": 0.0,
        "baseline": True,
    }


def work_facit(
    usable: Sequence[Any],
    battery: BatteryParams,
    review: DayReview,
    prices: Sequence[PriceSlot],
    end: datetime,
    next_end: datetime,
    day_quarters: int,
    wear: float,
    now: datetime,
    sell_margin: float = DEFAULT_SELL_MARGIN,
) -> Facit | None:
    """The executor's part of a day's perfect plan (`hindsight.py`): the energy left at midnight valued at the next
    day's mean buy price where held, else at the review's own end value; then the plans and the shares."""
    value = end_value_next_day(prices, end, next_end, battery, wear, day_refill(usable, battery))
    return facit_day(
        usable,
        battery,
        start_soc_pct=review.start_soc_pct,
        actual_cost=review.actual.cost,
        actual_end_soc_pct=review.actual.end_soc_pct,
        mode=review.mode,
        wear=wear,
        sell_margin=sell_margin,
        end_value=review.end_value if value is None else value,
        basis=BASIS_DAY if value is None else BASIS_NEXT_DAY,
        no_battery_cost=no_battery_cost(usable),
        day_quarters=day_quarters,
        now=now,
    )


#: The battery's own discharge and the site's import, each at least this (kW), for a house deficit to say anything.
DEFICIT_MIN_KW: Final = 0.5


def house_deficit_kw(
    facts: BatteryFacts, battery_ac_kw: float | None, grid_kw: float | None, car_kw: float | None
) -> float | None:
    """What a battery left to its own self-consumption is asked to discharge now (kW, `-`; `Bucket.asked_kw`): the
    house's deficit, its own discharge plus what the site still imports, the car's charge left out (some plants do
    not discharge into it). The mirror of a grid charge's command: a battery whose loop covers the house and stays
    steady clearly under the deficit has shown its discharge limit (`learned.py`, a Victron Multi inverting 6 kW
    behind a BMS that allows 16 kW), which no read limit may say (hass-victron has no nominal power). `None` unless
    the battery discharges and the site imports, each by `DEFICIT_MIN_KW` or more, with its mode free or not read
    (a battery run by another planner, or in its own managed mode, may hold back for its own reasons), its cells
    not cold, and the car read (`car_kw` `None`, a drawing charger not read: its charge would count as the house's).
    The same false saturation comes from any load the plant does not cover (a plant that covers per phase only up to
    a third of its rating, a load upstream of the battery's own CT); the steadiness of the run
    (`learned.STEADY_SPREAD`) is the guard there."""
    if battery_ac_kw is None or grid_kw is None or car_kw is None:
        return None
    if facts.management.state not in ("free", "unknown"):
        return None
    if facts.cell_temperature_c is not None and facts.cell_temperature_c < COLD_C:
        return None
    house_import = grid_kw - max(0.0, car_kw)
    if -battery_ac_kw < DEFICIT_MIN_KW or house_import < DEFICIT_MIN_KW:
        return None
    return battery_ac_kw - house_import


def _reviewed_names() -> list[str]:
    """The runs a day's review counts beside the plan, the same for the tick, a review again and a replay: every
    planning mode, the defensive and demand variants, don't add and the plan without the demand charge."""
    return [
        *(name for name in MODES if MODE_DEFS[name].plans), VARIANT_DEFENSIVE, VARIANT_DEMAND, VARIANT_NOADD,
        VARIANT_UNPRICED,
    ]


class BatteryPlanShadow:
    """The site's battery plan in shadow (see the module)."""

    def __init__(self, hass: HomeAssistant, site: SiteCapacityController) -> None:
        self.hass = hass
        self.site = site
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, store_key(site.entry_id))
        self.actuals = PlanActuals()
        self.reviews: list[DayReview] = []
        #: The value of the energy in the battery and each day's money split (`stored_value.py`).
        self.stored = StoredValue()
        #: The battery's size and rated power learnt from the quarter hours (`learned.py`), for a battery that does
        #: not say them; persisted.
        self.learned = LearnedBattery()
        self.memory = TriggerMemory()
        #: The quarter hour that ended ran a grid charge short of its plan (`plan_shadow.charge_short`): the next check
        #: plans again. Not kept over a restart.
        self._charge_short = False
        #: The plan in force: its slots and the SoC it started from.
        self.plan: tuple[PlannedSlot, ...] = ()
        self.soc_at_plan: float | None = None
        self.view: dict[str, Any] | None = None
        #: The site's mode (the plan in force), and every mode's plan and view as last planned (a mode skipped for
        #: the CPU budget has none).
        self.mode: str = DEFAULT_MODE
        self.mode_plans: dict[str, tuple[PlannedSlot, ...]] = {}
        self.mode_views: dict[str, dict[str, Any]] = {}
        self.modes_skipped: tuple[str, ...] = ()
        #: Each planning mode's best plan (`_solve_best`), where the best grid charge rule its plant's brand can reach
        #: lets more grid charge than the site's cap: what the night's review and the perfect plan replay for the
        #: comparison rows in place of `mode_plans`. Empty where the site's cap is that rule already (`mode_plans` are
        #: the best plans then). Never in force: control, `plan` and `mode_views` stay on the site's cap.
        self.best_plans: dict[str, tuple[PlannedSlot, ...]] = {}
        #: Whether the plans held were made with the best plans beside them (a record from before them: not until the
        #: first plan), and whether the CPU budget left a mode's best plan out (its plan in force stands in).
        self._best_ready = False
        self._best_fallback = False
        #: The best rule as last planned, for the diagnostics: `{cap_kw, rule, binds, skipped}`; and what the site
        #: needs to run it (`BEST_PHASE_HOLD`, `BEST_ACCEPTED`; `None` where it runs it already or nothing would).
        self.best: dict[str, Any] | None = None
        self.best_needs: str | None = None
        #: The learnt error bands over the plan's hours, and the defensive variant's inputs and view.
        self.bands: dict[str, BandView] = {}
        self.defensive_inputs: DefensiveInputs | None = None
        self.defensive_view: dict[str, Any] | None = None
        #: The demand variant's view as last planned (`None` while it is not planned), and the shaves last logged.
        self.demand_view: dict[str, Any] | None = None
        self.demand_status: str = DEMAND_NOT_NEEDED
        self._shaves_logged: Any = None
        #: Don't add is the plan in force (`_noadd_acts` at the last plan, and it planned).
        self.noadd_in_force = False
        #: The preheating SpotNav would ask for ahead of the plan's charges (`preheat.shadow_request`), never written,
        #: and the plan's charges held to a cold battery's power (`preheat.derate_shadow`); and their key as last logged.
        self.preheat: dict[str, Any] | None = None
        self.cold_derate: dict[str, Any] | None = None
        self._preheat_logged: Any = None
        self.status = STATUS_WAITING
        self.reason: str | None = None
        self.trigger: str | None = None
        self.made_at: datetime | None = None
        self.inputs: dict[str, Any] = {}
        #: The provisional day the plan last used (`None` when none), so the log says it once per day.
        self._provisional_day: date | None = None
        self.runs = 0
        self.skipped_busy = 0
        self.last_duration_s: float | None = None
        self._prices: list[PriceSlot] = []
        #: The price slots read for the export-limit rule (`sell_at`), once a quarter hour, with or without a plan.
        self._sell_prices: list[PriceSlot] = []
        self._sell_key: tuple[Any, ...] | None = None
        self._cap_kw: float | None = None
        #: The grid charge cap the plan in force was planned under (`_grid_cap`): `{cap_kw, rule, held_kwh, held_from}`.
        self.grid_cap: dict[str, Any] | None = None
        #: The cap key the trigger last used and when it changed (`_grid_cap_key`).
        self._cap_seen: tuple[float | None, datetime] | None = None
        self._facts = BatteryFacts()
        self._quarter: datetime | None = None
        self._checked_at: datetime | None = None
        #: When the battery's level was last read: a plant silent for less than `SILENCE_GRACE_S` plans nothing new.
        self._soc_read_at: datetime | None = None
        self._running = False
        #: Whether the sun's production for the reviews is being read (`_async_sun`).
        self._sun_running = False
        #: Whether a day's perfect plan is being worked out (`_async_facit`), and when each day was last tried.
        self._facit_running = False
        self._facit_tried: dict[date, datetime] = {}
        #: A review from before the AC side being rebuilt from the recorder (`review_rebuild.py`), and the days tried
        #: since the start (each once).
        self._rebuild_running = False
        self._rebuild_tried: set[date] = set()
        #: The day whose review is being planned again closed loop (`review_replay.py`), and the days tried since the
        #: start (each once: a day that could not be replayed keeps its open-loop review).
        self._replay_day: date | None = None
        self._replay_tried: set[date] = set()
        self._loaded = False
        self._closed = False
        #: The plan's and the sun's tasks in flight, cancelled at the shutdown.
        self._tasks: set[asyncio.Task[None]] = set()
        #: A replay that raised was told at WARNING once (`_async_replay`); later ones at DEBUG.
        self._replay_warned = False

    # ---- life

    async def async_start(self, now: datetime) -> None:
        try:
            stored = await self._store.async_load()
        except Exception:  # noqa: BLE001 - a broken store starts again
            _LOGGER.warning("The battery plan's record could not be read; starting a new one")
            stored = None
        try:
            self._restore(stored, now)
        except Exception:  # noqa: BLE001 - a record SpotNav cannot read must not stop the site; it starts again
            _LOGGER.warning("The battery plan's record could not be read; starting a new one", exc_info=True)
            self._reset_record()
        self._loaded = True
        try:
            migrate_sell_credit(self.hass, self.site.entry_id)
        except Exception:  # noqa: BLE001 - a hook value left in place prices nothing; it is tried again next start
            _LOGGER.warning("SpotNav could not move the site's credit per sold kWh to its electricity price")

    def halt(self) -> None:
        """The site shuts down: no solve runs or starts from here (the record is saved by `async_shutdown`)."""
        self._closed = True
        for task in list(self._tasks):
            task.cancel()

    async def async_shutdown(self) -> None:
        self.halt()
        if self._loaded:
            await self._store.async_save(self.as_dict())

    @staticmethod
    async def async_remove_stored(hass: HomeAssistant, entry_id: str) -> None:
        await Store(hass, STORE_VERSION, store_key(entry_id)).async_remove()

    def as_dict(self) -> dict[str, Any]:
        return {
            "actuals": self.actuals.as_dict(),
            "reviews": [review.as_dict() for review in self.reviews],
            "stored_value": self.stored.as_dict(),
            "learned": self.learned.as_dict(),
            "plan": {
                "soc_at_plan": self.soc_at_plan,
                "slots": [slot.as_row() for slot in self.plan],
                "mode": self.mode,
                "mode_slots": {mode: [slot.as_row() for slot in slots] for mode, slots in self.mode_plans.items()},
                # Beside `mode_slots`, which an older version reads alone (it reads past this key).
                **({"best": self._best_dict()} if self._best_ready else {}),
            },
        }

    def _best_dict(self) -> dict[str, Any]:
        return {
            "slots": {mode: [slot.as_row() for slot in slots] for mode, slots in self.best_plans.items()},
            "fallback": self._best_fallback,
            "needs": self.best_needs,
        }

    def _restore_best(self, raw: Any) -> None:
        """The best plans as kept (`_best_dict`); a record from before them, or one SpotNav cannot read, has none."""
        if not isinstance(raw, dict) or not isinstance(raw.get("slots"), dict):
            return
        plans: dict[str, tuple[PlannedSlot, ...]] = {}
        for mode, rows in raw["slots"].items():
            kept = [PlannedSlot.from_row(row) for row in rows] if isinstance(rows, list) else [None]
            if mode not in MODES or not MODE_DEFS[mode].plans or any(slot is None for slot in kept):
                return
            plans[mode] = tuple(slot for slot in kept if slot is not None)
        self.best_plans = plans
        self._best_fallback = raw.get("fallback") is True
        self.best_needs = raw.get("needs") if raw.get("needs") in (BEST_PHASE_HOLD, BEST_ACCEPTED) else None
        self._best_ready = True

    def _restore(self, raw: Any, now: datetime) -> None:
        if not isinstance(raw, dict):
            return
        self.actuals = PlanActuals.from_dict(raw.get("actuals"), now)
        self.stored = StoredValue.from_dict(raw.get("stored_value"))
        self.learned = LearnedBattery.from_dict(raw.get("learned"))
        stored_reviews = raw.get("reviews")
        reviews = [DayReview.from_dict(item) for item in stored_reviews] if isinstance(stored_reviews, list) else []
        self.reviews = [
            self._healed_basis(r) for r in sorted((r for r in reviews if r is not None), key=lambda r: r.day)
        ][-REVIEW_DAYS:]
        plan = raw.get("plan") if isinstance(raw.get("plan"), dict) else {}
        stored_slots = plan.get("slots")
        slots = [PlannedSlot.from_row(row) for row in stored_slots] if isinstance(stored_slots, list) else []
        # A record from before the modes kept an export variant (`export_slots`): not a mode, dropped.
        mode_slots = plan.get("mode_slots") if isinstance(plan.get("mode_slots"), dict) else {}
        for mode, rows in mode_slots.items():
            kept = [PlannedSlot.from_row(row) for row in rows or []] if isinstance(rows, list) else [None]
            if mode in REVIEWED and all(slot is not None for slot in kept):
                self.mode_plans[mode] = tuple(slot for slot in kept if slot is not None)
        self._restore_best(raw["plan"].get("best") if isinstance(raw.get("plan"), dict) else None)
        if mode_named(plan.get("mode")) is not None:
            self.mode = plan["mode"]
        soc = plan.get("soc_at_plan")
        if all(slot is not None for slot in slots) and isinstance(soc, (int, float)) and not isinstance(soc, bool):
            # Kept for the running slot's stability only; a new plan is made at the first check.
            self.plan = tuple(slot for slot in slots if slot is not None)
            self.soc_at_plan = float(soc)

    def _reset_record(self) -> None:
        """The restored parts set back to a new record's (after a record that could not be read)."""
        self.actuals = PlanActuals()
        self.reviews = []
        self.stored = StoredValue()
        self.learned = LearnedBattery()
        self.plan = ()
        self.soc_at_plan = None
        self.mode = DEFAULT_MODE
        self.mode_plans = {}
        self.best_plans = {}
        self._best_ready = self._best_fallback = False
        self.best_needs = None

    def _save(self) -> None:
        if self._closed:
            # Closed (unloaded or removed): the shutdown wrote the record, and a removed site's must not come back.
            return
        self._store.async_delay_save(self.as_dict, _SAVE_DELAY_S)

    def _start(self, job: Coroutine[Any, Any, None], name: str, *, background: bool = False) -> None:
        """A task kept until it ends, so the shutdown can cancel it. `background`: long executor work (a day planned
        again, its perfect plan) that Home Assistant's start-up must not wait for."""
        if background:
            task = self.hass.async_create_background_task(job, name, eager_start=False)
        else:
            task = self.hass.async_create_task(job, name, eager_start=False)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ---- the tick

    @property
    def _tz(self) -> str:
        return self.site.demand.tracker.tz

    def tick(self, now: datetime, facts: BatteryFacts) -> None:
        """One look (see the module). Never raises into the battery's tick."""
        if not self._loaded or self._closed:
            return
        if facts.battery_entity_id is not None:
            facts = with_learned(facts, self.learned)
        self._facts = facts
        if facts.battery_entity_id is None:
            self.status, self.reason = STATUS_NO_PLAN, "no_battery"
            return
        try:
            self._observe(now, facts)
            if facts.soc_pct is not None:
                self._soc_read_at = now
            elif self._soc_read_at is not None and (now - self._soc_read_at).total_seconds() < SILENCE_GRACE_S:
                # A plant whose link drops a minute or two (its entities unavailable): the plan in force stands, no
                # "no plan" while it is silent and no extra plan on its return.
                return
            if self._checked_at is None or (now - self._checked_at).total_seconds() >= CHECK_S:
                self._checked_at = now
                self._check(now, facts)
        except Exception:  # noqa: BLE001 - the plan must never disturb the site
            _LOGGER.debug("SpotNav battery plan: the tick failed", exc_info=True)

    def _ran_modes(self) -> dict[str, tuple[PlannedSlot, ...]]:
        """The series each mode's quarter hours replay in the review: its best plan where it has one, else its plan
        (`mode_plans`; the defensive and demand variants always, on the site's cap)."""
        return {**self.mode_plans, **{mode: slots for mode, slots in self.best_plans.items() if mode in self.mode_plans}}

    def _observe(self, now: datetime, facts: BatteryFacts) -> None:
        from ..execution.solar_execution import site_car_w, site_net_grid_w  # noqa: PLC0415 - it imports the site

        quarter = bucket_start(now)
        turned = quarter != self._quarter
        if turned:
            self._quarter = quarter
            self._quarter_turned(now)
            price = next((p for p in self._prices if p.start <= quarter < p.end), None)
            self.actuals.open(
                quarter,
                price=price,
                cap_kw=self._cap_kw,
                ran=slot_at(self.plan, quarter),
                ran_modes={mode: slot_at(slots, quarter) for mode, slots in self._ran_modes().items()},
            )
            if self._best_ready and not self._best_fallback and self.mode_plans:
                self.actuals.best.add(quarter)
        grid_w = site_net_grid_w(self.site)
        car_w = None if grid_w is None else site_car_w(self.hass, self.site, idle_unread_as_zero=True)
        grid_kw = None if grid_w is None else grid_w / 1000.0
        if facts.power_dc:
            # The inverter's loss learnt where the plant reads its own load and sun (`conversion_loss.py`).
            self.learned.conversion.observe(now, facts.power_kw, grid_kw, facts.plant_pv_kw, facts.plant_load_kw)
        car_kw = None if car_w is None else car_w / 1000.0
        battery_ac = (
            None
            if facts.power_kw is None
            else ac_kw(facts.power_kw, self.learned.conversion.loss(facts.power_dc), grid_kw)
        )
        asked = self._asked_kw(facts)
        if asked is None and not self._commanding():
            asked = house_deficit_kw(facts, battery_ac, grid_kw, car_kw)
        self.actuals.observe(now, grid_kw, car_kw, facts.power_kw, facts.soc_pct, battery_ac, asked)
        if turned:
            # After the reading above, which closed the quarter hour that just ended.
            self._learn_round_trip(now, facts)
            ended = self.actuals.buckets.get(quarter - BUCKET)
            if charge_short(ended) and self._controlled():
                self._charge_short = True

    def _learn_round_trip(self, now: datetime, facts: BatteryFacts) -> None:
        """The round trip from the battery's own meters (`round_trip.py`), at each quarter hour's turn."""
        ratings = [kw for kw in (facts.rated_charge_kw, facts.rated_discharge_kw) if kw is not None and kw > 0]
        # Counted at the battery, the plan turns it into an AC round trip itself (`learned.with_learned`); only on
        # facts that know the battery, so a passing start-up read does not flip it.
        if facts.battery_entity_id is not None:
            self.learned.round_trip.set_cap(DC_CAP if facts.power_dc else PLAN_CAP)
        before = self.learned.round_trip.efficiency
        if self.learned.round_trip.observe(
            now,
            facts.soc_pct,
            (facts.charged_total_kwh, facts.discharged_total_kwh),
            self.actuals.buckets.values(),
            max(ratings) if ratings else None,
            facts.capacity_kwh,
        ):
            _LOGGER.debug("SpotNav battery plan: round trip %s", self.learned.round_trip.view()["windows"][-1:])
        if self.learned.round_trip.efficiency != before:
            _LOGGER.debug("SpotNav battery plan: the round trip is now %s", self.learned.round_trip.efficiency)

    def _asked_kw(self, facts: BatteryFacts) -> float | None:
        """What SpotNav's control asks of the battery now (kW, + a grid charge, - a sale; `Bucket.asked_kw`): the
        rate its executor has standing, which already holds the fuse's and the site's caps, and the BMS' present
        charge limit where that is lower. `None` when it asks nothing, or the cells are cold (`COLD_C`): what a cold
        pack takes says nothing of its rating."""
        control = getattr(self.site, "battery_control", None)
        state = getattr(getattr(control, "executor", None), "state", None)
        if state is None or state.phase != "active" or not state.rate_kw or state.rate_kw <= 0:
            return None
        if facts.cell_temperature_c is not None and facts.cell_temperature_c < COLD_C:
            return None
        if state.action == ACTION_GRID_CHARGE:
            bms = facts.bms_charge_kw
            return state.rate_kw if bms is None else min(state.rate_kw, bms)
        if state.action == ACTION_EXPORT_DISCHARGE:
            return -state.rate_kw
        return None

    def _commanding(self) -> bool:
        """Whether SpotNav's control has a command standing now (its executor active), whatever the command: a hold
        or a capped discharge is no limit of the battery's own, so no house deficit is asked for it."""
        control = getattr(self.site, "battery_control", None)
        state = getattr(getattr(control, "executor", None), "state", None)
        return state is not None and state.phase == "active"

    def _controlled(self) -> bool:
        """Whether SpotNav controls the battery now (`BatteryControl.state` `on`); false where it cannot be read."""
        control = getattr(self.site, "battery_control", None)
        if control is None:
            return False
        try:
            return control.state() == "on"
        except Exception:  # noqa: BLE001 - a state that cannot be read is no control
            _LOGGER.debug("controlled: ignored failure (a state that cannot be read is no control)", exc_info=True)
            return False

    def _quarter_turned(self, now: datetime) -> None:
        """Completed hours to house rows and the forecast log; days that ended reviewed; old rows dropped."""
        tz = self._tz
        log = self.site.house_forecast.log
        for hour in self.actuals.close_hours(now, tz):
            log.record_actual(KIND_BATTERY, hour, self.actuals.soc_at_hour_end(hour, tz))
        if self._facts.battery_entity_id is not None and self.learned.learn(
            self.actuals.buckets.values(), now, capacity_kwh=self._facts.capacity_kwh
        ):
            _LOGGER.debug("SpotNav battery plan: learnt %s", self.learned.view())
        params, _reason, _estimates = limited_params(*battery_params(self._facts), self._facts)
        # The stored energy's value and each day's money (`stored_value.py`), from the quarter hours completed.
        usable = params.usable_kwh if params is not None else self._facts.capacity_kwh
        today = now.astimezone(time_zones.require_zone(tz)).date()
        buys = [p.buy for p in self._prices if p.start.astimezone(time_zones.require_zone(tz)).date() == today]
        self.stored.run(
            [bucket for bucket in self.actuals.buckets.values() if bucket.end <= now],
            tz,
            usable,
            sum(buys) / len(buys) if buys else None,
            controlled=self._controlled(),
        )
        if params is not None:
            wear, _unknown = self._wear()
            self._review_again(now, params, wear)
            reviewed = [review.day for review in self.reviews]
            planning = _reviewed_names()
            for day in days_to_review(self.actuals.buckets.values(), reviewed, now, tz):
                review = review_day(
                    day, self.actuals.buckets.values(), params, tz, now, planning, self.mode, self._demand_basis(day),
                    wear,
                )
                if review is not None:
                    review = replace(
                        review, modes_basis=modes_basis(self.actuals.buckets.values(), self.actuals.best, day, tz)
                    )
                    review = self._best_headline(review)
                    self.reviews.append(review)
                    _LOGGER.debug("SpotNav battery plan: %s reviewed, saving %.0f", day, review.saving)
            self.reviews = sorted(self.reviews, key=lambda r: r.day)[-REVIEW_DAYS:]
            self._ask_sun(now)
            self._ask_replay(now)
            self._ask_facit(now)
            self._ask_rebuild(now)
        self.actuals.prune(now)
        self._save()

    def _review_again(self, now: datetime, params: BatteryParams, wear: float = 0.0) -> None:
        """On a battery read at the battery (DC): the quarter hours from before the AC side turned with the loss known
        now, and the reviews from before it reviewed again while all their quarter hours are kept (`plan_shadow`, the
        battery on the AC side); an older review keeps its figures. [wear] is the site's, for the day's end value."""
        if not self._facts.power_dc:
            return
        loss = self.learned.conversion.loss(True)
        for bucket in self.actuals.buckets.values():
            bucket.fill_ac(loss)
        tz = self._tz
        zone = time_zones.require_zone(tz)
        kept: dict[date, int] = {}
        for bucket in self.actuals.buckets.values():
            day = bucket.start.astimezone(zone).date()
            kept[day] = kept.get(day, 0) + 1
        again: list[DayReview] = []
        for review in self.reviews:
            if review.battery_ac or kept.get(review.day, 0) != review.quarters:
                again.append(review)
                continue
            made = review_day(
                review.day,
                self.actuals.buckets.values(),
                params,
                tz,
                now,
                _reviewed_names(),
                review.mode,
                self._demand_basis(review.day),
                wear,
                replayed=self.actuals.replayed if review.replanned else None,
                recorded_plan=noadd_held(self.actuals.buckets.values(), review.day, tz),
            )
            if made is None:
                again.append(review)
                continue
            _LOGGER.debug("SpotNav battery plan: %s reviewed again on the AC side, saving %.0f", review.day, made.saving)
            again.append(
                self._best_headline(
                    replace(made, cell_temperature=review.cell_temperature, modes_basis=review.modes_basis)
                )
                if not made.replanned
                else replace(made, cell_temperature=review.cell_temperature, modes_basis=review.modes_basis)
            )
        self.reviews = again

    def _ask_rebuild(self, now: datetime) -> None:
        """Rebuild the first review from before the AC side whose quarter hours are gone (one at a time, each day once
        since the start), on a battery read at the battery."""
        if not self._facts.power_dc or self._rebuild_running or self._closed:
            return
        day = next(
            (r.day for r in self.reviews if r.battery_ac is None and r.day not in self._rebuild_tried), None
        )
        if day is None:
            return
        self._rebuild_tried.add(day)
        self._rebuild_running = True
        self._start(self._async_rebuild(day, now), "spotnav_battery_review_rebuild")

    async def _async_read_day_power(
        self, start: datetime, end: datetime
    ) -> tuple[dict[datetime, float], dict[datetime, float], timedelta] | None:
        """The site's grid and the battery's power (kW, import and charging positive) over [start, end) from the
        recorder: per five minutes where every entity has them, else per hour; `None` where either cannot be read."""
        from ..const import (  # noqa: PLC0415
            CONF_BATTERY_AGGREGATE_POWER_ENTITY,
            CONF_BATTERY_DISCHARGE_POWER_ENTITY,
            CONF_BATTERY_POWER_INVERTED,
        )
        from ..site.hour_statistics import (  # noqa: PLC0415 - it imports Home Assistant's recorder helpers
            KIND_POWER,
            UNIT_FACTORS,
            RecorderReader,
            Term,
            recorder_ready,
            site_series,
            term_five_minutes,
            term_watts,
        )

        if not recorder_ready(self.hass):
            return None
        config = self.site.config
        battery_id = config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY)
        if not battery_id:
            return None
        sign = -1.0 if config.get(CONF_BATTERY_POWER_INVERTED) else 1.0
        battery_terms = [Term(battery_id, KIND_POWER, sign)]
        discharge_id = config.get(CONF_BATTERY_DISCHARGE_POWER_ENTITY)
        if discharge_id:
            battery_terms.append(Term(discharge_id, KIND_POWER, -sign))
        grid_terms = list(site_series(self.hass, config).grid)
        terms = [*grid_terms, *battery_terms]
        if not grid_terms or any(term.kind != KIND_POWER for term in terms):
            return None
        reader = RecorderReader(self.hass)
        ids = {term.entity_id for term in terms}
        meta = await reader.metadata(ids)
        factors: dict[Term, float] = {}
        for term in terms:
            item = meta.get(term.entity_id)
            factor = None if item is None or not item.has_mean else UNIT_FACTORS[KIND_POWER].get(item.unit or "")
            if factor is None:
                return None
            factors[term] = factor
        short = await reader.short_rows(ids, start, end)
        step = timedelta(minutes=5)
        if not all(short.get(entity_id) for entity_id in ids):
            short = await reader.rows(ids, start, end, {"mean"})
            step = timedelta(hours=1)
        read = term_five_minutes if step < timedelta(hours=1) else term_watts

        def summed(group: list[Any]) -> dict[datetime, float]:
            series = [read(term, factors[term], short.get(term.entity_id, ())) for term in group]
            common = set(series[0]).intersection(*series[1:]) if series else set()
            return {moment: sum(item[moment] for item in series) / 1000.0 for moment in common}

        return summed(grid_terms), summed(battery_terms), step

    async def _async_rebuild(self, day: date, now: datetime) -> None:
        """[day]'s review from before the AC side counted again from the recorder (`review_rebuild.py`). Never
        raises; a day that cannot be rebuilt keeps its figures."""
        from .review_rebuild import rebuilt_quarters, rebuilt_review  # noqa: PLC0415

        try:
            review = next((item for item in self.reviews if item.day == day), None)
            params, _reason, _estimates = limited_params(*battery_params(self._facts), self._facts)
            if review is None or params is None or review.battery_ac is not None:
                return
            start, end = self._day_bounds(day)
            _end, next_end = self._day_bounds(day + timedelta(days=1))
            power = await self._async_read_day_power(start, end)
            prices = self._prices_after(day - timedelta(days=1))
            if power is None or not prices:
                _LOGGER.debug("SpotNav battery plan: %s cannot be rebuilt (no statistics or prices)", day)
                return
            grid, battery, step = power
            quarters, actual, loss_cost = rebuilt_quarters(
                start, end, grid, battery, step, prices, self._cap_kw, self.learned.conversion.loss(True)
            )
            wear, _unknown = self._wear()
            made: DayReview | None = await self.hass.async_add_executor_job(
                partial(
                    rebuilt_review, review, quarters, actual, loss_cost, params, self._prices_around(day), end, next_end,
                    day_quarters(day, self._tz), wear, now, self._sell_margin(),
                )
            )
            if made is None:
                _LOGGER.debug("SpotNav battery plan: %s cannot be rebuilt (%d quarter hours read)", day, len(quarters))
                return
            _LOGGER.debug(
                "SpotNav battery plan: %s rebuilt on the AC side from %s statistics, the battery's saving %.0f -> %.0f",
                day, "5-minute" if step < timedelta(hours=1) else "hourly", review.battery_saving or 0.0,
                made.battery_saving or 0.0,
            )
            current = next((item for item in self.reviews if item.day == day), None)
            if current is not review:
                # Changed meanwhile (its sun, its perfect plan): tried again at the next quarter hour, on the new one.
                self._rebuild_tried.discard(day)
                return
            self.reviews = [made if item is review else item for item in self.reviews]
            self._save()
        except Exception:  # noqa: BLE001 - a day that cannot be rebuilt keeps its figures
            _LOGGER.debug("SpotNav battery plan: %s could not be rebuilt", day, exc_info=True)
        finally:
            self._rebuild_running = False

    def _demand_basis(self, day: date) -> Any:
        """What [day]'s demand cost is measured against (`demand_plan.demand_basis`); `None` without a priced part or
        where it cannot be read (the review then has no demand cost)."""
        from ..pricing.price_source import site_demand_components  # noqa: PLC0415 - it imports the planner

        try:
            components = site_demand_components(self.hass, self.site.entry_id)
            if not components:
                return None
            tracker = self.site.demand.tracker
            return demand_basis(components, [*tracker.previous, *tracker.hours], day, tracker.tz)
        except Exception:  # noqa: BLE001 - a review without its demand cost is still a review
            _LOGGER.debug("SpotNav battery plan: the demand basis could not be read", exc_info=True)
            return None

    def _ask_sun(self, now: datetime) -> None:
        """Read what the sun gave for the reviews that wait for its production (one read at a time)."""
        waiting = [review.day for review in self.reviews if review.sun_quarters is None]
        if not waiting or self._sun_running or self._closed:
            return
        self._sun_running = True
        self._start(self._async_sun(waiting), "spotnav_battery_review_sun")

    async def _async_read_sun(self, first: datetime, end: datetime) -> dict[datetime, float] | None:
        """The sun's production per UTC quarter hour from the Energy dashboard's statistics (five minutes where the
        recorder has them, else the hour); `None` without solar statistics. Raises when they cannot be read."""
        from ..site.energy_statistics import async_energy_ids, async_statistics, summed  # noqa: PLC0415

        ids, _export = await async_energy_ids(self.hass)
        if not ids:
            return None
        hourly = summed(await async_statistics(self.hass, ids, first, end, "hour"), ids)
        five = summed(await async_statistics(self.hass, ids, first, end, "5minute"), ids)
        return sun_by_quarter(five, hourly)

    async def _async_sun(self, days: list[date]) -> None:
        """Fill the waiting reviews' sun figures (`review_baselines.py`); a failed read waits for the next quarter
        hour, the quarter hours being kept only a few days."""
        try:
            tz = self._tz
            zone = time_zones.require_zone(tz)
            first = datetime(days[0].year, days[0].month, days[0].day, tzinfo=zone).astimezone(timezone.utc)
            last = days[-1] + timedelta(days=1)
            end = datetime(last.year, last.month, last.day, tzinfo=zone).astimezone(timezone.utc)
            sun = await self._async_read_sun(first, end)
            filled: dict[date, DayReview] = {}
            for review in self.reviews:
                if review.day not in days or review.sun_quarters is not None:
                    continue
                usable = usable_buckets(self.actuals.buckets.values(), review.day, tz)
                filled[review.day] = review.with_sun(usable, sun or {}) if usable else replace(review, sun_quarters=0)
            if filled:
                self.reviews = [filled.get(review.day, review) for review in self.reviews]
                self._save()
        except Exception:  # noqa: BLE001 - the sun's figure waits for the next try
            _LOGGER.debug("SpotNav battery plan: the sun's production could not be read", exc_info=True)
        finally:
            self._sun_running = False

    # ---- the closed-loop review

    def _day_controlled(self, day: date) -> bool:
        """Whether SpotNav controlled the battery through [day] (at least `CONTROLLED_DAY_SHARE` of its quarter hours
        counted, `stored_value.DayMoney.controlled`); the control's state now where the day was not counted."""
        money = self.stored.days.get(day)
        if money is None or money.quarters <= 0:
            return self._controlled()
        return money.controlled >= CONTROLLED_DAY_SHARE * money.quarters

    def _healed_basis(self, review: DayReview) -> DayReview:
        """A stored review planned again closed loop on a day SpotNav did not control, kept with no `modes_basis`:
        before 3.5.2 such a replay marked the day so wherever the best rule held no more back than the site's cap, and
        the period's share of perfect then counted only the days marked best (the rest of a month left out). Its
        modes were planned under the best rule, so it is marked so; a day without its counted quarter hours is left."""
        if review.modes_basis is not None or not review.replanned:
            return review
        money = self.stored.days.get(review.day)
        if money is None or money.quarters <= 0 or money.controlled >= CONTROLLED_DAY_SHARE * money.quarters:
            return review
        return replace(review, modes_basis=MODES_BEST)

    def _best_headline(self, review: DayReview) -> DayReview:
        """On a day SpotNav did not control the battery, the headline (`DayReview.plan`) is the site's mode as the
        comparison rows planned it under the best grid charge rule (`modes_basis` `MODES_BEST`), not the plan in force
        under the site's fail-safe cap: the figure SpotNav would reach in control."""
        mode = review.mode
        if (
            review.modes_basis != MODES_BEST or mode is None or mode not in review.modes
            or self._day_controlled(review.day)
        ):
            return review
        return replace(review, plan=review.modes[mode])

    def _replay_due(self, review: DayReview) -> bool:
        """Whether [review]'s day wants its modes planned again closed loop (`review_replay.wants_replay`) and has not
        been tried since the start."""
        if review.replanned or review.day in self._replay_tried or review.battery_ac is None:
            return False
        if not wants_replay(self._day_controlled(review.day), review.soc_mae):
            return False
        return bool(usable_buckets(self.actuals.buckets.values(), review.day, self._tz))

    def _ask_replay(self, now: datetime) -> None:
        """Plan the first review that wants it again closed loop (one at a time, each day once since the start)."""
        if self._replay_day is not None or self._closed:
            return
        review = next((item for item in self.reviews if self._replay_due(item)), None)
        if review is None:
            return
        self._replay_tried.add(review.day)
        self._replay_day = review.day
        self._start(self._async_replay(review.day, now), "spotnav_battery_review_replay", background=True)

    def _replay_inputs(self, review: DayReview, now: datetime, params: BatteryParams) -> tuple[ReplayInputs, bool] | None:
        """What [review]'s day is planned again from (`review_replay.ReplayInputs`), and whether its modes are planned
        under the best grid charge rule (`MODES_BEST`): where that rule replaces the site's cap (`best_binds`) and where
        the site's cap holds no more back; `None` without the day's prices."""
        day, tz = review.day, self._tz
        start, end = self._day_bounds(day)
        buckets = tuple(b for b in self.actuals.buckets.values() if start <= b.start < end)
        prices = day_prices(sorted(buckets, key=lambda b: b.start), self._prices_after(day - timedelta(days=1)), start, end)
        if not prices or prices[-1].end < end:
            return None
        following = self._prices_after(day)
        before = [*self._prices_after(day - timedelta(days=3)), *self._prices_after(day - timedelta(days=2))]
        log = self.site.house_forecast.log
        house = house_with_measured(
            {hour: logged.forecast for hour, logged in log.hours(KIND_HOUSE_MEDIAN).items()}, buckets, day, tz
        )
        solar: dict[datetime, float] | None = None
        for kind in (KIND_SUN_CORRECTED, KIND_SUN):
            # The sun as the plans counted on it: corrected where that was logged for the day, else raw (as
            # `tools/replay_day.py` reads a day record).
            hours = {hour: logged.forecast * 1000.0 for hour, logged in log.hours(kind).items()}
            if any(start <= hour < end for hour in hours):
                solar = hours
                break
        wear, _unknown = self._wear()
        grid_cap, _rule = self._grid_cap(now)
        best_kw, _best_rule = self._best_cap(now, grid_cap)
        binds = best_binds(grid_cap, best_kw, params.max_charge_kw)
        if binds and not self._day_controlled(day):
            # The figure SpotNav would reach in control: the best grid charge rule its plant's brand can reach.
            grid_cap = best_kw
        # The modes are planned under the best rule both where it replaces the site's cap and where the site's own cap
        # holds no more back (`_keep_best`): only a controlled day under a cap the best rule would lift is not.
        best = not binds or not self._day_controlled(day)
        inputs = ReplayInputs(
            day=day,
            tz=tz,
            battery=params,
            modes=tuple(name for name in MODES if MODE_DEFS[name].plans),
            start_soc_pct=review.start_soc_pct,
            wear=wear,
            sell_margin=self._sell_margin(),
            prices=(*prices, *(p for p in following if p.start >= end)),
            house_by_hour=house,
            solar_wh_by_hour=solar,
            buckets=buckets,
            before=tuple(before),
            cap_kw=self._cap(),
            grid_charge_cap_kw=grid_cap,
            export_cap_kw=site_export_cap_kw(self.site),
            charge_room=self._charge_room(now),
            keep_min=keep_min_minor(self._currency()),
        )
        return inputs, best

    async def _async_replay(self, day: date, now: datetime) -> None:
        """[day]'s modes planned again closed loop in the executor, an hour of plans at a time, and the day reviewed
        on them (`review_replay.py`). Never raises; a day that cannot be planned again keeps its open-loop review."""
        try:
            review = next((item for item in self.reviews if item.day == day), None)
            params, _reason, _estimates = limited_params(*battery_params(self._facts), self._facts)
            if review is None or params is None:
                return
            made = self._replay_inputs(review, now, params)
            if made is None:
                _LOGGER.debug("SpotNav battery plan: %s cannot be planned again (no prices)", day)
                return
            inputs, best = made
            loop = ClosedLoop(inputs)
            started = time.monotonic()
            while await self.hass.async_add_executor_job(loop.step):
                if self._closed:
                    return
                if time.monotonic() - started > REPLAY_BUDGET_S:
                    _LOGGER.debug("SpotNav battery plan: %s planned again too slowly, kept open loop", day)
                    return
            if loop.failed or self._closed:
                _LOGGER.debug("SpotNav battery plan: %s could not be planned again, kept open loop", day)
                return
            current = next((item for item in self.reviews if item.day == day), None)
            if current is None:
                return
            again = self._review_replayed(current, params, loop.actions, now, best)
            if again is None:
                return
            self.actuals.replayed.update(loop.actions)
            _LOGGER.debug(
                "SpotNav battery plan: %s planned again closed loop in %.0f s, saving %.0f -> %.0f", day,
                time.monotonic() - started, current.saving, again.saving,
            )
            # Its facit is worked out again on the new runs.
            self._facit_tried.pop(day, None)
            self.reviews = [again if item.day == day else item for item in self.reviews]
            self._save()
        except Exception:  # noqa: BLE001 - the open-loop review stands
            if self._replay_warned:
                _LOGGER.debug("SpotNav battery plan: %s could not be planned again", day, exc_info=True)
            else:
                self._replay_warned = True
                _LOGGER.warning(
                    "SpotNav battery plan: %s could not be planned again; its open-loop review stands", day,
                    exc_info=True,
                )
        finally:
            self._replay_day = None

    def _review_replayed(
        self, current: DayReview, params: BatteryParams, actions: Mapping[datetime, Mapping[str, tuple[str, float]]],
        now: datetime, best: bool,
    ) -> DayReview | None:
        """[current]'s day reviewed again on its closed-loop [actions]: the same runs as the tick reviews (the
        variants on their recorded actions), and on a day don't add held (`noadd_held`) the recorded plan as the
        headline, since the replay plans the site's mode without the demand charge. `None` where it cannot be."""
        day = current.day
        wear, _unknown = self._wear()
        again = review_day(
            day, self.actuals.buckets.values(), params, self._tz, now, _reviewed_names(), current.mode,
            self._demand_basis(day), wear, replayed=actions,
            recorded_plan=noadd_held(self.actuals.buckets.values(), day, self._tz),
        )
        if again is None or not again.replanned:
            return None
        return replace(
            again,
            reviewed_at=current.reviewed_at,
            sun_gave=current.sun_gave,
            sun_quarters=current.sun_quarters,
            cell_temperature=current.cell_temperature,
            modes_basis=MODES_BEST if best else None,
        )

    # ---- the perfect plan

    def _facit_due(self, review: DayReview, now: datetime) -> bool:
        """Whether [review]'s day wants its perfect plan worked out (again) now."""
        if review.facit is not None and review.facit.basis == BASIS_NEXT_DAY:
            return False
        tried = self._facit_tried.get(review.day)
        if tried is not None and (now - tried).total_seconds() < FACIT_RETRY_S:
            return False
        if not usable_buckets(self.actuals.buckets.values(), review.day, self._tz):
            return False  # its quarter hours are gone (kept three days): as it is
        if self._replay_due(review) or self._replay_day == review.day:
            return False  # its modes' runs are planned again first (`_async_replay`)
        # A day worked out on its own end value waits for the next day's prices.
        return review.facit is None or self._prices_after_held(review.day)

    def _ask_facit(self, now: datetime) -> None:
        """Work out the perfect plan of the first reviewed day that wants one (one run at a time)."""
        if self._facit_running or self._closed:
            return
        review = next((item for item in self.reviews if self._facit_due(item, now)), None)
        if review is None:
            return
        self._facit_tried[review.day] = now
        self._facit_running = True
        self._start(self._async_facit(review.day, now), "spotnav_battery_facit", background=True)

    def _day_bounds(self, day: date) -> tuple[datetime, datetime]:
        zone = time_zones.require_zone(self._tz)
        following = day + timedelta(days=1)
        return (
            datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(timezone.utc),
            datetime(following.year, following.month, following.day, tzinfo=zone).astimezone(timezone.utc),
        )

    def _prices_after(self, day: date) -> list[PriceSlot]:
        """The buy prices with the fees of the day after [day], as held (nothing is fetched); empty without them."""
        from ..pricing.price_points import price_points  # noqa: PLC0415 - it imports the planner
        from ..runtime import domain_data  # noqa: PLC0415

        source = self._price_source()
        repository = domain_data(self.hass).price_repository
        if source is None or source.area is None or source.fiscal is None or repository is None:
            return []
        documents = []
        for offset in (1,):
            document = repository.day_snapshot(source.area_id, day + timedelta(days=offset)).document
            if document is None:
                return []
            documents.append(document)
        try:
            points = price_points(documents, currency=source.area.currency, fiscal=source.fiscal)
        except Exception:  # noqa: BLE001 - prices that cannot be read are no prices
            _LOGGER.debug("prices_after: ignored failure (prices that cannot be read are no prices)", exc_info=True)
            return []
        return price_slots(
            ((p.start, p.end, p.spot) for p in points), source.fiscal, export=self._export_rates(source)
        )

    def _prices_around(self, day: date) -> list[PriceSlot]:
        """The buy prices the value of the energy left at [day]'s end reads (`hindsight.end_value_next_day`): the day
        after it, and before those the day itself and the one before, where held."""
        after = self._prices_after(day)
        if not after:
            return []
        return [*self._prices_after(day - timedelta(days=2)), *self._prices_after(day - timedelta(days=1)), *after]

    def _prices_before(self, now: datetime) -> list[PriceSlot]:
        """The buy prices with the fees of the `EARLIER_PRICE_DAYS` days before today, as held (nothing is fetched): the
        days the end value's refill looks back on (`plan.default_end_value`). A day not held is left out."""
        from ..pricing.price_points import price_points  # noqa: PLC0415 - it imports the planner
        from ..runtime import domain_data  # noqa: PLC0415

        source = self._price_source()
        repository = domain_data(self.hass).price_repository
        if source is None or source.area is None or source.fiscal is None or repository is None:
            return []
        today = now.astimezone(time_zones.require_zone(source.area.tz)).date()
        slots: list[PriceSlot] = []
        for offset in range(EARLIER_PRICE_DAYS, 0, -1):
            try:
                document = repository.day_snapshot(source.area_id, today - timedelta(days=offset)).document
                if document is None:
                    continue
                points = price_points([document], currency=source.area.currency, fiscal=source.fiscal)
                slots.extend(price_slots(((p.start, p.end, p.spot) for p in points), source.fiscal))
            except Exception:  # noqa: BLE001 - prices that cannot be read are no prices
                _LOGGER.debug("prices_before: ignored failure (prices that cannot be read are no prices)", exc_info=True)
        return slots

    def _export_rates(self, source: Any, *, provisional: bool = False) -> Any:
        """The supplier's own export rates for the source's area (`pricing/export_rates.py`), `None` without; with
        [provisional] (the plan's, beside [price_days]), a next day not out yet repeated from today's where it can be.
        The review reads real rates only."""
        from ..pricing.export_rates import area_export_rates  # noqa: PLC0415

        return None if source is None else area_export_rates(self.hass, source.area_id, provisional=provisional)

    def _prices_after_held(self, day: date) -> bool:
        _start, next_end = self._day_bounds(day + timedelta(days=1))
        prices = self._prices_after(day)
        return bool(prices) and max(slot.end for slot in prices) >= next_end - timedelta(minutes=1)

    async def _async_cell_temperature(self, day: date) -> CellTemperature | None:
        """The day's cell temperature from the recorder's statistics, where the battery reports one."""
        from ..site.energy_statistics import async_mean_max_statistics  # noqa: PLC0415
        from .hindsight import cell_temperature  # noqa: PLC0415

        entity_id = self._facts.cell_temperature_entity
        if entity_id is None:
            return None
        start, end = self._day_bounds(day)
        rows, step_min = await async_mean_max_statistics(self.hass, entity_id, start, end)
        return cell_temperature(rows, step_min)

    async def _async_facit(self, day: date, now: datetime) -> None:
        """[day]'s perfect plan, worked out in the executor, kept beside its review. Never raises."""
        try:
            review = next((item for item in self.reviews if item.day == day), None)
            params, _reason, _estimates = limited_params(*battery_params(self._facts), self._facts)
            usable = usable_buckets(self.actuals.buckets.values(), day, self._tz)
            if review is None or params is None or not usable:
                return
            _start, end = self._day_bounds(day)
            _end, next_end = self._day_bounds(day + timedelta(days=1))
            prices = self._prices_around(day)
            wear, _unknown = self._wear()
            replanned = review.replanned
            if replanned:
                # The modes' runs as the closed-loop review planned them (`review_replay.py`).
                usable = [
                    replace(bucket, ran_modes={**bucket.ran_modes, **self.actuals.replayed.get(bucket.start, {})})
                    for bucket in usable
                ]
            try:
                temperature = await self._async_cell_temperature(day)
            except Exception:  # noqa: BLE001 - the temperature is a bonus
                _LOGGER.debug("SpotNav battery plan: the cell temperature could not be read", exc_info=True)
                temperature = review.cell_temperature
            made: Facit | None = await self.hass.async_add_executor_job(
                partial(
                    work_facit, usable, params, review, prices, end, next_end, day_quarters(day, self._tz), wear, now,
                    sell_margin=self._sell_margin(),
                )
            )
            if made is None:
                return
            own, yardstick = made.candidates.get("own"), made.yardstick
            above = own_above_log_minor(self._currency())
            if own is not None and yardstick is not None and own.saving > yardstick.saving + above:
                # Logged, never shown (nothing for the person to do): the model or the accounting is off that day.
                _LOGGER.debug(
                    "SpotNav battery plan: %s the battery's own way beat its perfect plan by %.0f", day,
                    own.saving - yardstick.saving,
                )
            current = next((item for item in self.reviews if item.day == day), None)
            if current is None or current.replanned != replanned:
                return  # planned again meanwhile: worked out again on the new runs
            self._facit_tried.pop(day, None)  # worked out: a later try waits only for the prices
            # Every run of the review is valued as the facit values the energy left at midnight (the next day's price
            # once held): the day's figures move with it, as the facit's do.
            self.reviews = [
                replace(
                    item, facit=made, cell_temperature=temperature or item.cell_temperature, end_value=made.end_value
                )
                if item.day == day
                else item
                for item in self.reviews
            ]
            _LOGGER.debug("SpotNav battery plan: %s against its perfect plan (%s): %s", day, made.basis, made.saving)
            self._save()
        except Exception:  # noqa: BLE001 - the perfect plan waits for the next try
            _LOGGER.debug("SpotNav battery plan: the perfect plan could not be worked out", exc_info=True)
        finally:
            self._facit_running = False

    # ---- the triggers

    def _price_source(self) -> Any:
        return site_price_source_of(self.hass, self.site)

    def _price_days(self, source: Any, now: datetime) -> list[Any]:
        """The documents of today and the next day in the area's zone, as held now (nothing is fetched)."""
        return price_days(self.hass, source, now)

    def _prices_key(self, now: datetime) -> Any:
        """What changes when the prices or the fees do: the source's area and fees, the documents held and the
        supplier's export rates."""
        source = self._price_source()
        documents = self._price_days(source, now)
        export = self._export_rates(source, provisional=True)
        return (
            None if source is None else (source.area_id, source.revision, source.price_sensor),
            tuple(
                (doc.day, doc.interval_count, doc.retrieved, doc.published, doc.provisional, hash(doc.prices))
                for doc in documents
            ),
            None if export is None else hash(export.key),
        )

    def _note_provisional(self, now: datetime) -> dict[str, str] | None:
        """The span the plan prices provisionally, logging at INFO once when a day first needs it and once when its
        real rates replace it (not on every replan)."""
        found = provisional_span(self._price_days(self._price_source(), now))
        day = None if found is None else found[0]
        if day != self._provisional_day:
            if day is not None:
                _LOGGER.info(
                    "SpotNav battery plan: planning %s on today's Octopus pattern until its rates are published", day
                )
            elif self._provisional_day is not None:
                _LOGGER.info(
                    "SpotNav battery plan: the published Octopus rates for %s replace the provisional ones",
                    self._provisional_day,
                )
            self._provisional_day = day
        return None if found is None else found[1]

    def buy_slots(self, now: datetime) -> list[PriceSlot]:
        """The price slots with every fee as the plan reads them, from the prices held (nothing is fetched); empty
        without prices or fees. The heat card's shadow rule and cost read them."""
        try:
            return self._read_prices(now)[1]
        except _NoPlan:
            return []

    def _read_prices(self, now: datetime) -> tuple[str, list[PriceSlot]]:
        """The area and its price slots with the fees, as a charger's plan prices them; `_NoPlan` without them."""
        from ..planning.planner import PlannerInputError  # noqa: PLC0415
        from ..pricing.price_points import price_points  # noqa: PLC0415 - it imports the planner

        source = self._price_source()
        if source is None or source.area is None:
            raise _NoPlan(NO_PRICES)
        fiscal = source.fiscal
        if fiscal is None:
            raise _NoPlan(NO_FEES)
        try:
            points = price_points(self._price_days(source, now), currency=source.area.currency, fiscal=fiscal)
        except PlannerInputError as err:
            raise _NoPlan(NO_PRICES) from err
        prices = price_slots(
            ((p.start, p.end, p.spot) for p in points), fiscal, export=self._export_rates(source, provisional=True)
        )
        if not any(price.end > now for price in prices):
            raise _NoPlan(NO_PRICES)
        return source.area_id, prices

    def sell_at(self, now: datetime) -> float | None:
        """What an exported kWh earns now (minor per kWh, `plan_shadow.sell_prices`), `None` when it is not known. Read
        once a quarter hour (and when the price's fees or source move) from the prices held (nothing is fetched), so
        the export-limit rule works without a battery."""
        source = self._price_source()
        key = (bucket_start(now), None if source is None else (source.area_id, source.revision, source.price_sensor))
        if key != self._sell_key:
            self._sell_key = key
            try:
                _area, self._sell_prices = self._read_prices(now)
            except _NoPlan:
                self._sell_prices = []
            except Exception:  # noqa: BLE001 - the rule must never disturb the site
                _LOGGER.debug("SpotNav export limit: the prices could not be read", exc_info=True)
                self._sell_prices = []
        return next((price.shown_sell for price in self._sell_prices if price.start <= now < price.end), None)

    def may_sell(self, now: datetime) -> bool:
        """Whether the battery may discharge to the grid now: what a sold kWh earns is known. Read live for each look,
        so a plan made (or restored from before a restart) on other fees or another source never sells. Without a
        price source there is no price to judge by, as before; fees that cannot be resolved are no known price."""
        source = self._price_source()
        if source is None:
            return True
        fiscal = source.fiscal
        if fiscal is None:
            return False
        if fiscal.sell_minor_per_kwh(0.0) is not None:
            return True
        quarter = bucket_start(now)
        export = self._export_rates(source, provisional=True)
        return export is not None and export.over(quarter, quarter + BUCKET) is not None

    def _sell_credit(self) -> float:
        """What a sold kWh earns beyond spot (minor units, no VAT): the electricity price's `sell_adjustment`, none
        without one or while the fees cannot be resolved."""
        source = self._price_source()
        fiscal = None if source is None else source.fiscal
        return 0.0 if fiscal is None else fiscal.sell_adjustment

    def _site_mode(self) -> tuple[str, bool]:
        """The site's mode (`MODE_KEY`) and whether the key held something unknown (then Balanced)."""
        entry = self.hass.config_entries.async_get_entry(self.site.entry_id)
        value = (self.site.config if entry is None else entry.data).get(MODE_KEY)
        if value is None:
            return DEFAULT_MODE, False
        mode = mode_named(value)
        return (DEFAULT_MODE, True) if mode is None else (mode.name, False)

    def _wear(self) -> tuple[float, bool]:
        """The wear per kWh each way in the area's currency: the site's own (`gate.CONF_WEAR`) when set, else the
        currency's; and whether the currency has none (then the SEK figure)."""
        source = self._price_source()
        currency = None if source is None or source.area is None else source.area.currency
        entry = self.hass.config_entries.async_get_entry(self.site.entry_id)
        return gate.site_wear(self.site.config if entry is None else entry.data, currency)

    def _currency(self) -> str | None:
        """The price area's currency; `None` without a price source."""
        source = self._price_source()
        return None if source is None or source.area is None else source.area.currency

    def _sell_margin(self) -> float:
        """The spread gate's margin per kWh sold in the area's currency (the SEK figure for one not listed)."""
        return sell_margin_minor_per_kwh(self._currency())

    def _car_windows(self) -> list[tuple[datetime, datetime, float]]:
        return site_car_windows(self.hass, self.site)

    def _cap(self) -> float | None:
        return site_import_cap_kw(self.hass, self.site)

    def _charge_margin_a(self, now: datetime) -> float:
        """The fuse guard's charge margin (A per phase, `BatteryControl.charge_margin_a`): the guard's own band
        alone without a control to ask (or when it cannot answer)."""
        control = getattr(self.site, "battery_control", None)
        try:
            margin = None if control is None else control.charge_margin_a(now)
        except Exception:  # noqa: BLE001 - the guard's band alone
            _LOGGER.debug("charge_margin: ignored failure (the guard's band alone)", exc_info=True)
            margin = None
        if isinstance(margin, bool) or not isinstance(margin, (int, float)) or not math.isfinite(margin):
            return HEADROOM_MARGIN_A
        return max(float(margin), HEADROOM_MARGIN_A)

    def _charge_room(self, now: datetime) -> ChargeRoom | None:
        return site_charge_room(self.hass, self.site, self._charge_margin_a(now), now)

    def _grid_cap(self, now: datetime) -> tuple[float | None, str]:
        """The most the plan may grid charge (kW) and the rule it rests on: what control obeys now
        (`BatteryControl.plan_grid_charge_cap`, the gate's own cap, computed once and shared). `(None, "import_limit")`
        is no cap of this kind (the plant's own import limit guards the fuse); a control that is not there, or whose
        cap is not a number, is 0: no grid charge is planned on a cap nobody knows."""
        control = getattr(self.site, "battery_control", None)
        if control is None:
            return 0.0, "unknown"
        try:
            cap, rule = control.plan_grid_charge_cap(now)
        except Exception:  # noqa: BLE001 - an unknown cap allows no grid charge
            _LOGGER.debug("grid_cap: ignored failure (no grid charge is planned)", exc_info=True)
            return 0.0, "error"
        if cap is None:
            return (None, rule) if rule == "import_limit" else (0.0, "unknown")
        if isinstance(cap, bool) or not isinstance(cap, (int, float)) or not math.isfinite(cap) or cap < 0:
            return 0.0, "unknown"
        return float(cap), rule

    def _best_cap(self, now: datetime, live: float | None) -> tuple[float | None, str]:
        """The best grid charge rule the plant's brand can reach (`BatteryControl.best_grid_charge_cap`): its cap
        (`None`: none) and its rule; the site's cap [live] with `BEST_LIVE` where it is that rule, or it cannot be
        read."""
        control = getattr(self.site, "battery_control", None)
        if control is None:
            return live, BEST_LIVE
        try:
            cap, rule = control.best_grid_charge_cap(now)
        except Exception:  # noqa: BLE001 - the comparison falls back on the site's cap
            _LOGGER.debug("best_cap: ignored failure (the site's cap stands in)", exc_info=True)
            return live, BEST_LIVE
        if rule not in (BEST_PHASE_HOLD, BEST_ACCEPTED):
            return live, BEST_LIVE
        if cap is not None and (isinstance(cap, bool) or not isinstance(cap, (int, float)) or not math.isfinite(cap)):
            return live, BEST_LIVE
        return (None if cap is None else max(0.0, float(cap))), rule

    def _keep_best(self, solved: Solved, planned: bool, best_kw: float | None, rule: str) -> None:
        """Keep the best plans (`_solve_best`) beside the plan in force; where the best rule holds no more back than the
        site's cap, the modes' plans are the best plans and none is kept apart."""
        self.best_plans = {
            name: planned_slots(item.plan.decisions) for name, item in solved.best.items() if MODE_DEFS[name].plans
        } if planned else {}
        self._best_fallback = bool(solved.best_skipped)
        self._best_ready = True
        self.best_needs = rule if planned else None
        self.best = {
            "cap_kw": None if best_kw is None else round(best_kw, 2),
            "rule": rule,
            "binds": planned,
            "skipped": list(solved.best_skipped),
        }

    def _grid_cap_key(self, now: datetime) -> float | None:
        """The grid charge cap as the plan's trigger sees it, in steps (`GRID_CAP_STEP_KW`). A cap that falls, or that
        reaches 0 or goes from no cap to a number, makes a new plan at once (the plan in force charges more than control now allows); a
        rise only counts after `GRID_CAP_RISE_S`, so the load-balancing steps of a charging car do not plan again
        every minute (the plan is on the safe side meanwhile)."""
        cap = self._grid_cap(now)[0]
        key = None if cap is None else math.floor(cap / GRID_CAP_STEP_KW) * GRID_CAP_STEP_KW
        seen = self._cap_seen
        if seen is None:
            self._cap_seen = (key, now)
            return key
        before, since = seen
        if key == before:
            return key
        low, high = (math.inf if before is None else before), (math.inf if key is None else key)
        # Tightening is at once: a fall, to 0, or from no cap to a number. Loosening waits like any rise.
        if high < low or (now - since).total_seconds() >= GRID_CAP_RISE_S:
            self._cap_seen = (key, now)
            return key
        return before

    def _keys(self, now: datetime, facts: BatteryFacts) -> dict[str, Any]:
        windows = self._car_windows()
        return {
            "prices_key": self._prices_key(now),
            "forecast_key": self.site.house_forecast.refreshes,
            "hour": hour_start(now, self._tz),
            "inputs_key": (
                facts.soc_pct is not None,
                facts.capacity_kwh,
                facts.max_charge_kw,
                facts.max_discharge_kw,
                # Learnt slowly (`round_trip.py`): a change is rare and worth a new plan.
                facts.round_trip_efficiency,
                facts.sun_round_trip_efficiency,
                facts.discharge_loss,
                tuple(windows),
                self._cap(),
                # The guard's charge margin (rarely changes: a battery's latency learnt), whole amps.
                round(self._charge_margin_a(now)),
                self._grid_cap_key(now),
                self._site_mode(),
                self._wear(),
            ),
        }

    def mode_changed(self, now: datetime) -> None:
        """The site's mode or wear was written: plan again at once, not at the next check."""
        if not self._loaded or self._closed or self._facts.battery_entity_id is None:
            return
        try:
            self._checked_at = now
            self._check(now, self._facts)
        except Exception:  # noqa: BLE001 - the plan must never disturb the site
            _LOGGER.debug("SpotNav battery plan: the mode change could not start a plan", exc_info=True)

    def _check(self, now: datetime, facts: BatteryFacts) -> None:
        keys = self._keys(now, facts)
        expected = None if self.soc_at_plan is None else expected_soc_at(self.plan, self.soc_at_plan, now)
        trigger = replan_trigger(
            self.memory, now, soc_now=facts.soc_pct, expected_soc=expected, charge_short=self._charge_short, **keys
        )
        if trigger is None:
            return
        if self._running:
            self.skipped_busy += 1
            return
        memory = self.memory
        memory.planned_at = now
        memory.prices_key, memory.forecast_key = keys["prices_key"], keys["forecast_key"]
        memory.hour, memory.inputs_key = keys["hour"], keys["inputs_key"]
        if trigger == TRIGGER_SOC:
            memory.soc_replan_at = now
        # Any plan made now counts the shortfall: it starts from the SoC as it is.
        self._charge_short = False
        self._running = True
        self._start(self.async_plan(now, trigger), "spotnav_battery_plan")

    # ---- the plan

    async def async_plan(self, now: datetime, trigger: str) -> None:
        """Gather the inputs, solve in the executor, keep the plan. Never raises."""
        self._running = True
        started = time.monotonic()
        self.trigger = trigger
        try:
            await self._async_plan(now)
        except _NoPlan as no_plan:
            self.status, self.reason = STATUS_NO_PLAN, no_plan.reason
            _LOGGER.debug("SpotNav battery plan: no plan (%s)", no_plan.reason)
        except PlanInputError as err:
            self.status, self.reason = STATUS_NO_PLAN, f"invalid_input:{err.code}"
            _LOGGER.debug("SpotNav battery plan: the inputs were refused (%s)", error_text(err))
        except Exception:  # noqa: BLE001 - the plan must never disturb the site
            self.status, self.reason = STATUS_NO_PLAN, FAILED
            _LOGGER.debug("SpotNav battery plan: the plan failed", exc_info=True)
        finally:
            self._running = False
            self.runs += 1
            self.last_duration_s = round(time.monotonic() - started, 3)

    async def _async_plan(self, now: datetime) -> None:
        from ..planning.hybrid_forecast import async_read_forecast_wh  # noqa: PLC0415 - it imports the runtime

        facts = self._facts
        tz = self._tz
        params, reason, estimates = limited_params(*battery_params(facts), facts)
        if params is None or facts.soc_pct is None:
            raise _NoPlan(reason or "no_soc")
        area_id, prices = self._read_prices(now)
        self._prices = prices
        provisional = self._note_provisional(now)
        cap = self._cap_kw = self._cap()
        grid_cap, grid_rule = self._grid_cap(now)
        best_kw, best_rule = self._best_cap(now, grid_cap)
        best_planned = best_binds(grid_cap, best_kw, params.max_charge_kw)
        charge_room = self._charge_room(now)

        entries = list(self.site.config.get(CONF_SOLAR_FORECAST_ENTRIES) or [])
        solar = None
        solar_sources: tuple[str, ...] = ()
        solar_basis: str | None = None
        if entries:
            read = await async_read_forecast_wh(self.hass, entries, now=now, site=self.site)
            solar, solar_sources = read.wh_hours, read.sources_read
        if solar is not None and solar_sources == (SOLAR_FORECAST_OWN,):
            # SpotNav's own forecast: as made, never corrected (the correction is learnt against a provider's).
            solar_basis = SOLAR_RAW
        elif solar is not None:
            sun = self.site.solar_correction
            solar, solar_basis = corrected_solar_wh(
                solar, sun.state, observed_max_kwh=sun.observed_max_kwh, array_kwp=sun.array_kwp
            )

        site_house = self.site.house_forecast
        if self.actuals.rows and site_house.history.gross_migrated_at is None:
            # The plan's own rows of before, handed to the site once: its whole load starts with them.
            await site_house.async_take_rows(sorted(self.actuals.rows.items()), now)
        house, basis, with_sun = site_house.battery_house_by_hour()
        house_source = HOUSE_GROSS if basis == BASIS_GROSS else HOUSE_SITE
        rows_basis = (ROWS_GROSS if with_sun else ROWS_NET) if house_source == HOUSE_GROSS else None
        if house_source == HOUSE_SITE:
            estimates = (*estimates, EST_HOUSE_COUNTS_BATTERY)
        if solar is not None and rows_basis != ROWS_GROSS:
            estimates = (*estimates, EST_SOLAR_IN_HOUSE)

        mode, mode_unknown = self._site_mode()
        wear, wear_unknown = self._wear()
        if mode_unknown:
            estimates = (*estimates, EST_MODE_UNKNOWN)
        if wear_unknown:
            estimates = (*estimates, EST_WEAR_CURRENCY)
        keeps: dict[str, tuple[str, float] | None] = {}
        # The plan in force is don't add's where it acts, else the site's mode's; the other is kept by its own name.
        in_force_name = VARIANT_NOADD if self.noadd_in_force else self.mode
        for name in REVIEWED:
            if name == in_force_name:
                held = self.plan
            elif name == self.mode and self.noadd_in_force:
                held = self.mode_plans.get(VARIANT_UNPRICED, ())
            else:
                held = self.mode_plans.get(name, ())
            running = slot_at(held, now)
            keeps[name] = None if running is None else (running.action, running.battery_kw)
        # The best plans keep their own series stable (each mode's best plan as held, else its plan).
        best_keeps: dict[str, tuple[str, float] | None] = {}
        for name in REVIEWED:
            held_best = self.best_plans.get(name)
            running = slot_at(held_best, now) if held_best else None
            best_keeps[name] = keeps.get(name) if not held_best else (
                None if running is None else (running.action, running.battery_kw)
            )
        windows = self._car_windows()
        log = site_house.log
        sun_kind = KIND_SUN_CORRECTED if solar_basis == SOLAR_CORRECTED else KIND_SUN
        misses = (
            pairs_from_log(log.hours(KIND_HOUSE_MEDIAN)),
            pairs_from_log(log.hours(sun_kind)) if solar is not None else [],
            site_house.holidays,
        )
        hour_caps, ceilings, peak_now = self._demand_inputs(now)
        acting = self._noadd_acts()
        solved = await self.hass.async_add_executor_job(
            partial(
                _solve, now, tz, prices, house, solar, windows, cap, params, facts.soc_pct, mode, wear, keeps, misses,
                sell_margin=self._sell_margin(), hour_caps=hour_caps, ceilings=ceilings, peak_now=peak_now,
                grid_charge_cap_kw=grid_cap, before=self._prices_before(now),
                export_cap_kw=site_export_cap_kw(self.site), charge_room=charge_room, keep_min=keep_min_minor(self._currency()),
                best=(best_kw, best_keeps) if best_planned else None, noadd_in_force=acting,
            )
        )
        if self._closed:
            return
        plans, skipped, slots, more = solved.plans, solved.skipped, solved.slots, solved.estimates
        # Don't add in force where the site's acts and it planned; the site's mode as planned otherwise.
        self.noadd_in_force = acting and solved.noadd is not None
        unpriced = plans[mode]
        result = solved.noadd if self.noadd_in_force and solved.noadd is not None else unpriced
        in_force_slots = solved.noadd_slots if self.noadd_in_force else slots
        decisions = result.plan.decisions
        self.mode = mode
        self.plan = planned_slots(decisions)
        self.soc_at_plan = float(facts.soc_pct)
        self._keep_preheat(now, facts, params.max_charge_kw)
        self.actuals.note_first(self.plan, self.soc_at_plan)
        self.site.house_forecast.log.record_forecast(KIND_BATTERY, soc_by_hour_end(decisions, tz), now)
        self.view = plan_view(result, in_force_slots)
        self.mode_views = {name: _mode_view(item, slots) for name, item in plans.items() if name != mode}
        self.mode_views[mode] = self.view if not self.noadd_in_force else plan_view(unpriced, slots)
        # Self-consumption does not plan: its "plan" is the baseline, which needs no slot of its own in the actuals.
        self.mode_plans = {
            name: planned_slots(item.plan.decisions) for name, item in plans.items() if MODE_DEFS[name].plans
        }
        current = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        self.bands = {
            "house": view(solved.house_band, {start: kw for start, kw in house.items() if start >= current}),
            "sun": view(solved.sun_band, {start: wh / 1000.0 for start, wh in (solar or {}).items() if start >= current}),
        }
        self.defensive_inputs = solved.defensive_inputs
        self.defensive_view = None
        if solved.defensive is not None:
            self.mode_plans[VARIANT_DEFENSIVE] = planned_slots(solved.defensive.plan.decisions)
            self.defensive_view = plan_view(solved.defensive, solved.defensive_slots)
        self._keep_best(solved, best_planned, best_kw, best_rule)
        held = solved.grid_held
        self.grid_cap = {
            "cap_kw": None if grid_cap is None else round(grid_cap, 2),
            "rule": grid_rule,
            "held_kwh": None if held is None else round(held[0], 2),
            "held_from": None if held is None else held[1].isoformat(),
        }
        self._keep_demand(solved, needed(ceilings, hour_caps, cap))
        if solved.noadd is not None:
            # Both kept by their own names for the review, whichever is in force (`VARIANT_NOADD`).
            self.mode_plans[VARIANT_NOADD] = planned_slots(solved.noadd.plan.decisions)
            self.mode_plans[VARIANT_UNPRICED] = planned_slots(unpriced.plan.decisions)
        self.modes_skipped = skipped
        self.status, self.reason, self.made_at = STATUS_PLANNED, None, now
        self.inputs = {
            "soc_pct": facts.soc_pct,
            "battery": {
                "plant_max_kw": facts.plant_max_kw,
                # Which limit set each rating (`BatteryFacts.limits`).
                "limits": facts.limits(),
                "reserve_soc_pct": facts.reserve_soc_pct,
                "usable_kwh": params.usable_kwh,
                "max_charge_kw": params.max_charge_kw,
                "max_discharge_kw": params.max_discharge_kw,
                # The cells' temperature read at the plan (the plan in force is not derated for it: `preheat`).
                "cell_temperature_c": facts.cell_temperature_c,
                "min_soc_pct": params.min_soc_pct,
                "round_trip_efficiency": params.round_trip_efficiency,
                "sun_round_trip_efficiency": params.sun_round_trip_efficiency,
                "discharge_loss": params.discharge_loss,
            },
            "price_area": area_id,
            # The slots priced on today's pattern until the day's own rates are published (`price_days`); `None` when
            # every price is a published one.
            "provisional": provisional,
            "import_cap_kw": None if cap is None else round(cap, 3),
            # What the fuse guard lets a grid charge fill (`plan_shadow.charge_import_cap_kw`).
            "charge_room": None if charge_room is None else {
                "cap_kw": None if charge_room.cap_kw is None else round(charge_room.cap_kw, 3),
                "house_share": round(charge_room.house_share, 3), "basis": charge_room.basis,
                "margin_a": round(self._charge_margin_a(now), 2),
            },
            "grid_charge_cap": self.grid_cap,
            "house": house_source,
            "gross_hours": site_house.history.gross_in_window(now),
            "house_rows": rows_basis,
            "solar_statistics": list(site_house.solar_statistics),
            "solar_sources": list(solar_sources),
            "solar": solar_basis,
            "car_windows": len(windows),
            "slots": len(slots),
            "sell_credit": self._sell_credit(),
            "mode": mode,
            "wear": wear,
            "horizon_end": slots[-1].end.isoformat(),
            "estimates": sorted(set(estimates) | set(more)),
        }
        self._save()

    def _keep_preheat(self, now: datetime, facts: BatteryFacts, max_charge_kw: float) -> None:
        """The plan in force's charges held to a cold battery's power and the preheating SpotNav would ask for ahead of
        them (shadow, never written), logged to the site's change log when either changes."""
        try:
            self.cold_derate = derate_shadow(self.plan, facts.cell_temperature_c, max_charge_kw, now)
        except Exception:  # noqa: BLE001 - a shadow beside the plan never stops it
            _LOGGER.debug("SpotNav battery plan: the cold derate shadow failed", exc_info=True)
            self.cold_derate = None
        try:
            adapter = next((item for item in ADAPTERS if item.brand == facts.brand), None)
            spec = None if adapter is None else adapter.preheat
            self.preheat = shadow_request(
                self.plan, facts, now, time_zones.require_zone(self._tz),
                slots=30 if spec is None else spec.slots,
                manual_option=None if spec is None else spec.manual_option,
            )
        except Exception:  # noqa: BLE001 - a shadow beside the plan never stops it
            _LOGGER.debug("SpotNav battery plan: the preheating shadow failed", exc_info=True)
            self.preheat = None
        derate = self.cold_derate
        key = (request_key(self.preheat), None if derate is None else (derate["derate"], tuple(map(tuple, derate["slots"]))))
        if key == self._preheat_logged or (key == (None, None) and self._preheat_logged is None):
            return
        self._preheat_logged = key
        request = self.preheat
        self.site._log_target(  # noqa: SLF001 - the site's own debug log
            None,
            "battery_preheat",
            would_write=request is not None,
            cell_c=facts.cell_temperature_c,
            slots=[] if request is None else [[slot["start"], slot["end"], slot["power_kw"]] for slot in request["slots"]],
            derate=None if derate is None else derate["derate"],
            short_kwh=None if derate is None else derate["short_kwh"],
            written=False,
        )

    def _demand_inputs(
        self, now: datetime
    ) -> tuple[dict[datetime, float], dict[datetime, tuple[float, float, date | None]], float | None]:
        """The demand variant's hard caps per hour, soft ceilings and the running day's peak so far; none where they
        cannot be read."""
        try:
            caps, ceilings = site_hour_caps(self.hass, self.site, now), site_ceilings(self.site)
        except Exception:  # noqa: BLE001 - the shadow variant never stops the plan in force
            _LOGGER.debug("SpotNav battery plan: the demand variant's inputs could not be read", exc_info=True)
            return {}, {}, None
        try:
            peak = site_peak_so_far(self.site, now)
        except Exception:  # noqa: BLE001 - without it the running day starts from its ceiling
            _LOGGER.debug("SpotNav battery plan: the day's peak so far could not be read", exc_info=True)
            peak = None
        return caps, ceilings, peak

    def _noadd_acts(self) -> bool:
        """Whether the site's don't add acts (`SiteDemandCeiling.acting`): the plan in force is then don't add's."""
        return bool(getattr(getattr(self.site, "demand_ceiling", None), "acting", False))

    def _keep_demand(self, solved: Solved, wanted: bool) -> None:
        """Keep the demand variant's plan and view, and log its shaves when they changed."""
        self.demand_view = None
        if solved.demand is None:
            self.mode_plans.pop(VARIANT_DEMAND, None)
            if not wanted:
                self.demand_status = DEMAND_NOT_NEEDED
            elif VARIANT_DEMAND in solved.skipped:
                self.demand_status = DEFENSIVE_SKIPPED
            else:
                self.demand_status = STATUS_NO_PLAN
            return
        self.demand_status = STATUS_PLANNED
        self.mode_plans[VARIANT_DEMAND] = planned_slots(solved.demand.plan.decisions)
        self.demand_view = plan_view(solved.demand, solved.demand_slots)
        shaves = shave_rows(solved.demand.plan.decisions, solved.demand_slots)
        # Logged when the shaves change; the running slot is cut to start now, so its own start is left out.
        first = solved.demand_slots[0].start.isoformat()
        key = [row[0:2] for row in shaves if row[0] != first]
        if shaves and key != self._shaves_logged:
            self._shaves_logged = key
            self.site._log_target(  # noqa: SLF001 - the site's own debug log
                None,
                "battery_shave",
                demand=round(solved.demand.plan.demand, 2),
                baseline_demand=round(solved.demand.baseline.demand, 2),
                slots=shaves,
            )
        elif not shaves:
            self._shaves_logged = None

    # ---- what is shown

    def _defensive_status(self) -> str:
        if self.defensive_view is not None:
            return STATUS_PLANNED
        if VARIANT_DEFENSIVE in self.modes_skipped:
            return DEFENSIVE_SKIPPED
        return NO_BAND if self.defensive_inputs is None else STATUS_NO_PLAN

    def snapshot(self) -> dict[str, Any]:
        """`battery.plan` in the diagnostics: the plan, its inputs, the quarter hours beside it and the reviews."""
        management = self._facts.management.state
        quarters = sorted(self.actuals.buckets.values(), key=lambda bucket: bucket.start)[-SHOWN_QUARTERS:]
        return {
            "state": "shadow",
            # A battery that runs its own way is planned all the same, as a benchmark: nothing is written either way.
            "benchmark": management != "free",
            "management": management,
            "status": self.status,
            "reason": self.reason,
            "trigger": self.trigger,
            "made_at": None if self.made_at is None else self.made_at.isoformat(),
            "runs": self.runs,
            "skipped_busy": self.skipped_busy,
            "last_duration_s": self.last_duration_s,
            "inputs": dict(self.inputs),
            # The size and rated power learnt where the integration reads none, and the samples behind them.
            "learned": self.learned.view(self._facts.power_dc),
            # The plan in force: the site's mode's.
            "mode": self.mode,
            "plan": self.view,
            # Every mode planned on the same inputs (the site's among them); those the CPU budget left out are named.
            "modes": {name: self.mode_views.get(name) for name in MODES},
            "modes_skipped": list(self.modes_skipped),
            # The best grid charge rule the plant's brand can reach, which the modes' comparison rows are planned under
            # (never in force): `binds` where it holds back less than the site's cap, so each mode is planned twice;
            # `skipped` the modes the CPU budget left out (their plans stand in); `needs` what the site needs to run it.
            "best": None if self.best is None else {**self.best, "needs": self.best_needs},
            # The learnt error bands: per hour [p10, the median the plan counts on, p90] (house kW, sun kWh).
            "band": {name: band.as_dict() for name, band in self.bands.items()},
            # The site's mode planned on the band's pessimistic side (the house's p90 in the dear hours, the sun's
            # p10): a shadow beside the modes, reviewed with them, never in force.
            "defensive": {
                "status": self._defensive_status(),
                "inputs": None if self.defensive_inputs is None else self.defensive_inputs.as_dict(),
                "plan": self.defensive_view,
            },
            # The site's mode planned with the demand charge priced in (shadow, never in force; `demand_plan.py`).
            "demand": {"status": self.demand_status, "plan": self.demand_view},
            # Don't add is the plan in force (`_noadd_acts`); its plan and the unpriced one are in `mode_slots`.
            "noadd_in_force": self.noadd_in_force,
            # The preheating SpotNav would ask for ahead of the plan's charges on a cold battery (`preheat.py`):
            # never written, the recipe is not field tested.
            "preheat": {"request": self.preheat, "derate": self.cold_derate},
            "quarters": [bucket.view() for bucket in quarters],
            # Per day, side by side: what the battery really did, each mode's plan on the same measured load and
            # sun, and self-consumption; and the days kept summed.
            "reviews": [review.as_dict() for review in self.reviews],
            "review_totals": review_totals(self.reviews),
        }
