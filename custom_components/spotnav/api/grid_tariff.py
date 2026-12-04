"""The grid tariff beyond the fixed transfer fee, as the card and the app show and change it.

The tariff is the electricity price entry's (`planning/auto_settings.py:GridTariff`): a grid fee that is a
percentage of the spot price (`transfer_percent`), a grid fee inside a high-load window that replaces the transfer
fee there (`transfer_high`), and that window. Every charger pricing with the entry follows it.

The dashboard's optional `grid_tariff` block (`serialize_grid_tariff`), present exactly where `price_source` is
(the charger prices with an electricity price entry):

    {entry_id, write_revision, transfer_percent, transfer_high, high_load_window, demand,
     supplier_markup, sell_adjustment, sell_fixed, fee_bands, sells, writable}

* `transfer_percent`/`transfer_high`: `{policy, explicit_value, effective_value, unit}`. `policy` is `off`,
  `manual` or `included` (the area's published price already holds the grid fee: locked like `transfer`, nothing
  added, whatever is stored). `explicit_value` is what is stored, `effective_value` what is added (`null` while
  off or included). `unit` is `%` for the percentage and the area's minor unit per kWh for the high-load fee.
* `supplier_markup`/`sell_adjustment` (additive): the electricity supplier's two figures, which are no grid fee but
  live on the same price entry, each `{policy, explicit_value, effective_value, unit}` with `policy` `off` or `manual`
  (never `included`: no area's published price holds them) and `unit` the area's minor unit per kWh.
  `supplier_markup` is added to each bought kWh before VAT, as the other fees are (`planning/planner.py:
  effective_minor_per_kwh`). `sell_adjustment` is what a sold kWh earns beyond the spot price, as it is paid out:
  never with VAT, and negative for a deduction (`planning/planner.py:FiscalChoice.sell_minor_per_kwh`).
* `sell_fixed` (additive): a fixed price for each sold kWh (a feed-in tariff), `{policy, explicit_value,
  effective_value, unit}` with `policy` `off` or `manual` and `unit` the area's minor unit per kWh. While on, a sold kWh
  earns it in every slot, in place of spot plus `sell_adjustment` (`planning/planner.py:FiscalChoice.sell_minor_per_kwh`);
  a supplier's own export rates still win where read.
* `fee_bands` (additive): the grid fee by time band, `[{name, days, from_month, to_month, start, end, fee}]` or `null`
  (`pricing/tariff_schedule.py`). `days` is `all`, `weekdays`, `mon_sat`, `weekends`, `saturday` or `sunday` (a public
  holiday counts as a Sunday); months 1-12 wrapping over the new year; `start`/`end` quarter hours `"HH:MM"` of the
  area's clock (`end` up to `24:00`, an end before the start wrapping over midnight); `fee` the grid fee in the band
  (the area's minor unit per kWh, before VAT), replacing the grid fee and the high-load fee there. The first band that
  holds an interval wins. Locked (priced as nothing) while the area's price includes the grid fee.
* `sells` (additive): whether anything is sold on this price, so that the card shows `sell_adjustment` only where it
  can matter. True when any site whose chargers use this price entry has a home battery (its level entity, or a
  battery power entity), a solar forecast, solar production statistics on the Energy dashboard, or a measured grid
  export (the meter's separate export entity); see `price_sells`. The card also shows the row whenever the figure is
  on or set, whatever this says. Read-only and derived: never written.
* `high_load_window`: `{days, from_month, to_month, from_hour, to_hour}` or `null`. `days` is `all`, `weekdays`
  (Monday to Friday) or `mon_sat`; months 1-12, both included, wrapping over the new year (11 to 3 is November to
  March, 1 to 12 all year); whole hours of the area's own clock, `from_hour` 0-23 and `to_hour` 1-24, wrapping over
  midnight when `from_hour` is after `to_hour` (equal is refused). A night's hours belong to the day they start on
  (`planning/planner.py:HighLoadWindow`).
* `demand`: the demand charge and the import target, measured on the charger's site (`serialize_demand`):

      {components, available, reason, price_unit, per_component, hour, import_target_kw, effective_target_kw}

  `components` is the price entry's demand-charge components as a write states them
  (`[{window, top_n, price_per_kw: {winter, summer}}]`, at most three, empty for none; `window` `null` counts all
  hours, else it is a window of the high-load window's shape). A part may also carry its grid company's `peak`
  rules (`{period_min: 60|15, min_kw, step_kw, step_factor}`, `planning/auto_settings.py:DemandComponent`), present
  only where they differ from an hourly peak billed as measured; a writer that does not edit them sends them back as
  read. The power level likewise may carry `period_min: 15`. `available` is whether the site can measure them:
  `reason` is `no_site` (the charger is in no site) or `needs_total_grid_power` (a direct site without the meter's
  total grid power), `null` while available. `price_unit` is the area's major unit per kW (`kr/kW`), `null` while
  the area is not listed. `per_component` is aligned with `components` while the site measures (else empty): each
  `{bar_kw, free_kw, price_per_kw, days_counted, peaks: [{date, start, kw}]}` for the month so far on the area's
  clock (`planning/demand_charge.py`; `price_per_kw` is this month's season's). `hour` is the clock hour running
  now, `{start, kw_so_far, kwh_so_far}`, or `null` before it has a reading: `kw_so_far` the mean import over the
  time measured so far, `kwh_so_far` the energy. `import_target_kw` is the site's import target (`null` for none),
  set in the site's settings (`import_target_kw` in `spotnav/update_entity_config`). `effective_target_kw` is the
  level the running hour is held under (`site/import_target.effective_target`): the target lifted to the month's
  free level where a demand-charge part counts the hour and the month has already reached more (the month's peak),
  else the target itself; `null` without a target or where the site cannot measure.
  `power_level` (additive) is the price entry's power level as a write states it (`{level_kw, window, outside}`,
  `null` for none; `window` `null` holds it in all hours, else in the window's hours, or with `outside` in the hours
  the window does not count, `planning/auto_settings.py:PowerLevel`). `level_count` (additive) is what the site
  measured of it, `null` without a level or where the site cannot measure: `{used, allowed, exceeded, counts_now,
  next_counted_start}`, the complete hours over the level in its hours in the rolling 12 months (`exceeded`, their
  starts, oldest first; `used` how many), how many are allowed (`allowed`, 3), whether the level holds in the running
  hour, and the start of the next hour it holds in within two days (the running one while `counts_now`; `null` for
  none). A plan never exceeds it; a release of the import target that would is asked with the count.
* `write_revision`: the price entry's write counter, which a write names as `expected_write_revision`.
* `writable`: whether this caller may change it (an administrator; the paired app).

One write, a full replacement of the three parts (and of the demand-charge components when the body names them),
compare-and-set against the entry's write counter:

* WebSocket `spotnav/update_grid_tariff {charger_id, expected_write_revision, grid_tariff}`, administrators only,
  answering `{ok: true, grid_tariff: <block>}` or a stable error code; `site_id` in place of `charger_id` writes the
  electricity price the site reads (`site_price_source`; a site without chargers too) and answers with the site's
  block (its `demand` measured on that site);
* the webhook action `update_grid_tariff {expected_write_revision, grid_tariff}` for its own charger, answering
  `{ok, error, field_errors, grid_tariff}` with the block re-read now.

`grid_tariff` is `{transfer_percent: {enabled, value}, transfer_high: {enabled, value}, high_load_window}` and,
optionally, `demand_components` (the list as `demand.components` states it; absent keeps the stored components, so
a writer that does not know them leaves them alone), `power_level` (as `demand.power_level` states it, `null` removes
it; absent keeps the stored one), `supplier_markup` and `sell_adjustment` (each `{enabled,
value}`; absent keeps the stored figure the same way; only `sell_adjustment` takes a negative value), `sell_fixed`
(`{enabled, value}`, absent keeps it) and `fee_bands` (the list as the block states it, `null` removes them, absent
keeps them; at most 16 bands). A fee that is on needs its figure (no area suggests one); the
high-load fee needs a window. A component needs `top_n` 1, 3 or 5, a window of whole hours (or `null`) and prices
that are `null` or not negative. A part written without `peak` rules in an area whose households have one capacity tariff takes that tariff's
(`planning/demand_presets.py`: Belgium 15 minutes and at least 2.5 kW, Austria 15 minutes). A tariff equal to the
stored one (all off equals none stored) writes nothing and
leaves the write counter. Refusals: `invalid_fiscal` (the body, with the field that is wrong), `revision_conflict`
(the entry was written since), `spotnav_no_price_entry` (the charger prices with its own settings; the block is
absent then), and the charger lookup's codes.
* `demand.plans` (additive; an app reads it after opting in with `demand_plans`): what the plans do with the
  demand charge, `{state, reason, acts_from, keep_under_kw}` or `null` where the site cannot measure. `state` is
  `acting` (the plans keep the month's peaks low: `site/demand_ceiling.py`) or `shadow`, with `reason` `no_ceiling`
  (nothing priced now), `top_one` (a part bills one peak a month: shown only in 3.1), `new_price` (priced less than 14
  days ago, `acts_from` the day it acts) or `learning` (fewer than 14 days measured). `keep_under_kw` is aligned with
  `components`: the level each part's counted hours are kept under this month, `null` where it is not priced now.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Final, Mapping

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback, HomeAssistant

from ..planning.auto_settings import (
    AutoSettingsError,
    DEMAND_COMPONENTS,
    POWER_LEVEL,
    PowerLevel,
    demand_components_from,
    DemandComponent,
    FEE_BANDS,
    fee_bands_from,
    FiscalOverride,
    GridTariff,
    high_load_window_dict,
    high_load_window_from,
    SELL_ADJUSTMENT,
    SELL_FIXED,
    SUPPLIER_FEES,
    SUPPLIER_MARKUP,
)
from ..planning.demand_presets import with_area_rules
from ..planning.first_run import site_for_charger
from ..planning.demand_charge import hour_start
from ..pricing.price_source import (
    async_write_price_entry,
    entry_source_for,
    PriceSource,
    site_power_level,
    site_price_source,
)
from ..runtime import site_controller_for
from ..site.demand_tracker import DemandSnapshot
from ..site.solar_capability import REASON_NEEDS_TOTAL_GRID_POWER, solar_capability
from ..const import (
    CONF_BATTERY_AGGREGATE_POWER_ENTITY,
    CONF_CHARGER_ENTRY_IDS,
    CONF_ENTRY_TYPE,
    CONF_GRID_POWER_SOURCE,
    CONF_MEASUREMENT_MODE,
    CONF_SOLAR_FORECAST_ENTRIES,
    DOMAIN,
    ENTRY_TYPE_SITE,
)
from ..site.import_target import stored_import_target_kw
from ..site.measurement_source import grid_power_source_from_dict
from .common import ERROR_CHARGER_REQUIRED, ERROR_NOT_ADMIN, is_admin, lookup_charger, lookup_site
from .entity_fields import ERR_INVALID_VALUE

_LOGGER = logging.getLogger(__name__)

#: The charger prices with its own settings: there is no electricity price entry to hold a grid tariff.
ERROR_NO_PRICE_ENTRY: Final = "spotnav_no_price_entry"

#: The body's keys, all required.
GRID_TARIFF_KEYS: Final = frozenset({"transfer_percent", "transfer_high", "high_load_window"})
FEE_KEYS: Final = frozenset({"enabled", "value"})
#: The body's optional keys: each absent one keeps what is stored.
OPTIONAL_KEYS: Final = frozenset({DEMAND_COMPONENTS, POWER_LEVEL, *SUPPLIER_FEES, FEE_BANDS, SELL_FIXED})
#: How far ahead the dashboard looks for the next hour a power level holds in (`level_count.next_counted_start`).
LEVEL_LOOKAHEAD_H: Final = 48

POLICY_OFF: Final = "off"
POLICY_MANUAL: Final = "manual"
POLICY_INCLUDED: Final = "included"

#: Why a site cannot measure the demand charge or the import target (`demand.reason`).
DEMAND_NO_SITE: Final = "no_site"
DEMAND_NEEDS_TOTAL_GRID_POWER: Final = REASON_NEEDS_TOTAL_GRID_POWER
DEMAND_REASONS: Final = (DEMAND_NO_SITE, DEMAND_NEEDS_TOTAL_GRID_POWER)


@dataclass(frozen=True, slots=True)
class CapturedDemand:
    """The charger's site's measurement of its demand charge and import target, read once."""

    available: bool
    reason: str | None
    #: What the site's hours bill per component and the running hour; `None` while nothing is measured.
    snapshot: DemandSnapshot | None
    import_target_kw: float | None
    #: The level the running hour is held under (the target lifted to the month's free level), `None` without one.
    effective_target_kw: float | None = None
    #: The power level's exceedances in the rolling year (`planning/demand_cost.LevelCount`), `None` without a level
    #: or where the site cannot measure; whether the level holds in the running hour, and the next hour it holds in.
    level_count: Any = None
    level_counts_now: bool = False
    level_next_start: datetime | None = None
    #: What the plans do with the demand charge (`demand_plans`), `None` where the site cannot measure.
    plans: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class CapturedGridTariff:
    """One charger's price entry's grid tariff, read once."""

    entry_id: str
    write_revision: int
    tariff: GridTariff
    #: The area's published price already includes the grid fee.
    included: bool
    #: The area's minor unit, `None` while the area is not listed.
    minor_unit: str | None
    #: The area's major unit (a demand charge's price per kW), `None` while the area is not listed.
    major_unit: str | None = None
    demand: CapturedDemand = CapturedDemand(available=False, reason=DEMAND_NO_SITE, snapshot=None, import_target_kw=None)
    #: Something is sold on this price (`price_sells`).
    sells: bool = False


def capture_grid_tariff(hass: HomeAssistant, charger_id: str) -> CapturedGridTariff | None:
    """The charger's price entry's grid tariff, or `None` while it prices with its own settings."""
    source = entry_source_for(hass, charger_id)
    if source is None or source.entry_id is None:
        return None
    captured = _captured(source)
    return replace(
        captured,
        demand=capture_demand(hass, charger_id, captured.tariff.demand, captured.tariff.power_level),
        sells=price_sells(hass, source.entry_id),
    )


def capture_site_grid_tariff(hass: HomeAssistant, site: ConfigEntry) -> CapturedGridTariff | None:
    """The grid tariff of the electricity price a site reads (`site_price_source`), with or without chargers, or
    `None` while no price applies to it."""
    source = site_price_source(hass, site.entry_id)
    if source is None or source.entry_id is None:
        return None
    captured = _captured(source)
    return replace(
        captured,
        demand=capture_site_demand(hass, site, captured.tariff.demand, captured.tariff.power_level),
        sells=price_sells(hass, source.entry_id),
    )


def site_sells(hass: HomeAssistant, site: ConfigEntry) -> bool:
    """Whether the site can sell energy: a home battery (its level entity, or a battery power entity), a solar
    forecast, the Energy dashboard's solar production statistics, or a measured grid export (the meter's separate
    export entity). Read from what the site and its controller already hold; nothing is looked up."""
    data = site.data
    if data.get(CONF_SOLAR_FORECAST_ENTRIES) or data.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY):
        return True
    source = grid_power_source_from_dict(data.get(CONF_GRID_POWER_SOURCE))
    if source is not None and source.power_export:
        return True
    controller = site_controller_for(hass, site.entry_id)
    if controller is None:
        return False
    return bool(controller.battery_shadow.facts.battery_entity_id) or bool(controller.house_forecast.solar_statistics)


def price_sells(hass: HomeAssistant, entry_id: str) -> bool:
    """Whether any site that reads this electricity price entry (`site_price_source`, so a site without chargers
    too), or whose chargers price with it, `site_sells`."""
    for site in hass.config_entries.async_entries(DOMAIN):
        if site.data.get(CONF_ENTRY_TYPE) != ENTRY_TYPE_SITE:
            continue
        own = site_price_source(hass, site.entry_id)
        uses = own is not None and own.entry_id == entry_id
        for charger_id in [] if uses else site.data.get(CONF_CHARGER_ENTRY_IDS) or []:
            source = entry_source_for(hass, charger_id)
            if source is not None and source.entry_id == entry_id:
                uses = True
                break
        if uses and site_sells(hass, site):
            return True
    return False


def capture_demand(
    hass: HomeAssistant,
    charger_id: str,
    components: tuple[DemandComponent, ...],
    power_level: PowerLevel | None = None,
) -> CapturedDemand:
    """What the charger's site measures for `components`, its power level and its import target (see the module)."""
    site = site_for_charger(hass, charger_id)
    if site is None:
        return CapturedDemand(available=False, reason=DEMAND_NO_SITE, snapshot=None, import_target_kw=None)
    return capture_site_demand(hass, site, components, power_level)


def _level_hours(level: PowerLevel, now: datetime, tz: str) -> tuple[bool, datetime | None]:
    """Whether `level` holds in the hour running at `now`, and the start of the next hour it holds in (the running one
    while it does) within `LEVEL_LOOKAHEAD_H`, `None` for none."""
    current = hour_start(now, tz)
    for offset in range(LEVEL_LOOKAHEAD_H):
        start = current + timedelta(hours=offset)
        if level.counts(start, tz):
            return offset == 0, start
    return False, None


def capture_site_demand(
    hass: HomeAssistant,
    site: ConfigEntry,
    components: tuple[DemandComponent, ...],
    power_level: PowerLevel | None = None,
) -> CapturedDemand:
    """What a site measures for `components` and its import target (see the module)."""
    capability = solar_capability(site.data.get(CONF_MEASUREMENT_MODE), site.data.get(CONF_GRID_POWER_SOURCE))
    target = stored_import_target_kw(site.data)
    if not capability.capable:
        return CapturedDemand(
            available=False, reason=DEMAND_NEEDS_TOTAL_GRID_POWER, snapshot=None, import_target_kw=target
        )
    controller = site_controller_for(hass, site.entry_id)
    snapshot = None if controller is None else controller.demand.snapshot(components, import_target_kw=target)
    effective = None
    if controller is not None and target is not None:
        try:
            effective = controller.effective_import_target_kw(target)
        except Exception:  # noqa: BLE001 - a figure shown only: the target itself stands in for it
            _LOGGER.debug("capture_site_demand: ignored failure (a figure shown only: the target itself stands in for it)", exc_info=True)
            effective = target
    count = None
    counts_now, next_start = False, None
    if controller is not None and power_level is not None:
        try:
            # The window with the installation's holidays, as the hold reads it.
            level = site_power_level(hass, site.entry_id) or power_level
            now = controller.demand.now()
            count = controller.demand.level_count(level, now)
            counts_now, next_start = _level_hours(level, now, controller.demand.tracker.tz)
        except Exception:  # noqa: BLE001 - a figure shown only
            _LOGGER.debug("capture_site_demand: the power level could not be counted", exc_info=True)
            count = None
    plans = None
    if controller is not None:
        try:
            plans = demand_plans(controller.demand_ceiling, components)
        except Exception:  # noqa: BLE001 - shown only
            _LOGGER.debug("capture_site_demand: the plans' figures could not be read", exc_info=True)
    return CapturedDemand(
        available=True,
        reason=None,
        snapshot=snapshot,
        plans=plans,
        import_target_kw=target,
        effective_target_kw=effective,
        level_count=count,
        level_counts_now=counts_now,
        level_next_start=next_start,
    )


def demand_plans(ceiling: Any, components: tuple[DemandComponent, ...]) -> dict[str, Any]:
    """The block's `demand.plans` (see the module): whether the plans keep the month's peaks low (`acting`) or only
    show what they would do (`shadow`, with why), from when they will, and per component the level they keep its
    counted hours under this month (`None` where it is not priced now)."""
    state = getattr(ceiling, "state", None)
    # The site's parts are the entry's, in order (with the installation's holidays in their windows).
    parts = () if state is None or len(state.parts) != len(components) else state.parts
    keep: list[float | None] = []
    for index in range(len(components)):
        part = parts[index] if parts else None
        priced = part is not None and part.marginal > 0 and part.threshold_kw is not None
        keep.append(_kw(part.threshold_kw) if priced else None)
    acts_from = ceiling.acts_from()
    return {
        "state": "acting" if ceiling.acting else "shadow",
        "reason": None if ceiling.acting else ceiling.acting_reason,
        "acts_from": None if acts_from is None else acts_from.isoformat(),
        "keep_under_kw": keep,
    }


def demand_needs_grid_power(captured: CapturedGridTariff | None) -> bool:
    """Whether a demand-charge component or the site's import target is set where the site cannot measure it: the
    "Get started" row pointing at the site's total grid power (`setup_checklist.py`)."""
    if captured is None or captured.demand.reason != DEMAND_NEEDS_TOTAL_GRID_POWER:
        return False
    return bool(captured.tariff.demand) or captured.demand.import_target_kw is not None


def _captured(source: PriceSource) -> CapturedGridTariff:
    assert source.entry_id is not None
    area = source.area
    return CapturedGridTariff(
        entry_id=source.entry_id,
        write_revision=source.write_revision,
        tariff=source.overrides.grid_tariff or GridTariff(),
        included=area is not None and area.includes("grid_fee"),
        minor_unit=None if area is None or not area.minor_unit else area.minor_unit,
        major_unit=None if area is None or not area.major_unit else area.major_unit,
    )


def _fee(fee: FiscalOverride, unit: str | None, included: bool) -> dict[str, Any]:
    if included:
        policy = POLICY_INCLUDED
    else:
        policy = POLICY_MANUAL if fee.enabled else POLICY_OFF
    return {
        "policy": policy,
        "explicit_value": fee.value,
        "effective_value": fee.value if policy == POLICY_MANUAL else None,
        "unit": unit,
    }


def _kw(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


def serialize_demand(captured: CapturedGridTariff) -> dict[str, Any]:
    """The block's `demand` (see the module)."""
    tariff = captured.tariff
    demand = captured.demand
    snapshot = demand.snapshot
    per_component: list[dict[str, Any]] = []
    hour: dict[str, Any] | None = None
    if snapshot is not None:
        for month in snapshot.components:
            per_component.append(
                {
                    "bar_kw": _kw(month.bar_kw),
                    "free_kw": _kw(month.free_kw),
                    "price_per_kw": month.price_per_kw,
                    "days_counted": month.days_counted,
                    "peaks": [
                        {"date": peak.day.isoformat(), "start": peak.start.isoformat(), "kw": _kw(peak.kw)}
                        for peak in month.peaks
                    ],
                }
            )
        running = snapshot.running
        mean = None if running is None else running.mean_kw()
        if running is not None and mean is not None:
            hour = {
                "start": running.start.isoformat(),
                "kw_so_far": _kw(mean),
                "kwh_so_far": _kw(running.import_wh / 1000),
            }
    return {
        "components": [component.as_dict() for component in tariff.demand],
        "available": demand.available,
        "reason": demand.reason,
        "price_unit": None if captured.major_unit is None else f"{captured.major_unit}/kW",
        "per_component": per_component,
        "hour": hour,
        "import_target_kw": demand.import_target_kw,
        "effective_target_kw": _kw(demand.effective_target_kw),
        POWER_LEVEL: None if tariff.power_level is None else tariff.power_level.as_dict(),
        "level_count": _level_count(demand) if tariff.power_level is not None else None,
        DEMAND_PLANS: demand.plans,
    }


def _level_count(demand: CapturedDemand) -> dict[str, Any] | None:
    """The block's `demand.level_count` (see the module), `None` while nothing is counted."""
    count = demand.level_count
    if count is None:
        return None
    return {
        "used": count.used,
        "allowed": count.allowed,
        "exceeded": [start.isoformat() for start in count.exceeded],
        "counts_now": demand.level_counts_now,
        "next_counted_start": None if demand.level_next_start is None else demand.level_next_start.isoformat(),
    }


#: The `reads` name an app opts in to the plans' figures with (`demand.plans`), and the key.
READS_DEMAND_PLANS: Final = "demand_plans"
DEMAND_PLANS: Final = "plans"


def without_demand_plans(block: Any) -> Any:
    """A `grid_tariff` block without `demand.plans`, for an app before it."""
    if not isinstance(block, dict):
        return block
    demand = block.get("demand")
    if not isinstance(demand, dict) or DEMAND_PLANS not in demand:
        return block
    return {**block, "demand": {key: value for key, value in demand.items() if key != DEMAND_PLANS}}


#: The `reads` name an app opts in to the power level with (`demand.power_level`, `demand.level_count`).
READS_POWER_LEVEL: Final = "power_level"
#: The demand block's keys an app before the power level does not read.
POWER_LEVEL_KEYS: Final = (POWER_LEVEL, "level_count")


def without_power_level(block: Any) -> Any:
    """A `grid_tariff` block without the power level's two keys in its `demand`, for an app before them."""
    if not isinstance(block, dict):
        return block
    demand = block.get("demand")
    if not isinstance(demand, dict) or not set(POWER_LEVEL_KEYS) & set(demand):
        return block
    return {**block, "demand": {key: value for key, value in demand.items() if key not in POWER_LEVEL_KEYS}}


#: The `reads` name an app opts in to the fixed sell price and the fee bands with (`sell_fixed`, `fee_bands`).
READS_FEE_BANDS: Final = "fee_bands"
#: The block's keys an app before them does not read.
FEE_BAND_KEYS: Final = (SELL_FIXED, FEE_BANDS)


def without_fee_bands(block: Any) -> Any:
    """A `grid_tariff` block without the fixed sell price and the fee bands, for an app before them."""
    if not isinstance(block, dict) or not set(FEE_BAND_KEYS) & set(block):
        return block
    return {key: value for key, value in block.items() if key not in FEE_BAND_KEYS}


def serialize_grid_tariff(grid_tariff: CapturedGridTariff | None, *, can_act: bool) -> dict[str, Any] | None:
    """The dashboard's `grid_tariff` block (see the module), or `None` for none."""
    if grid_tariff is None:
        return None
    captured = grid_tariff
    tariff = captured.tariff
    window = tariff.high_load_window
    minor_per_kwh = None if captured.minor_unit is None else f"{captured.minor_unit}/kWh"
    return {
        "entry_id": captured.entry_id,
        "write_revision": captured.write_revision,
        "transfer_percent": _fee(tariff.transfer_percent, "%", captured.included),
        "transfer_high": _fee(tariff.transfer_high, minor_per_kwh, captured.included),
        "high_load_window": None if window is None else high_load_window_dict(window),
        "demand": serialize_demand(captured),
        SUPPLIER_MARKUP: _fee(tariff.supplier_markup, minor_per_kwh, included=False),
        SELL_ADJUSTMENT: _fee(tariff.sell_adjustment, minor_per_kwh, included=False),
        SELL_FIXED: _fee(tariff.sell_fixed, minor_per_kwh, included=False),
        FEE_BANDS: None if tariff.fee_bands is None else tariff.fee_bands.as_list(),
        "sells": captured.sells,
        "writable": bool(can_act),
    }


class GridTariffRefusal(Exception):
    """A stable-code refusal of a write; nothing was written."""

    def __init__(self, code: str, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        #: The request field that is not of its type, else `None`.
        self.field = field


def _invalid(message: str, field: str = "grid_tariff") -> GridTariffRefusal:
    return GridTariffRefusal("invalid_fiscal", message, field)


def _decode_fee(raw: Any, name: str, *, signed: bool = False) -> FiscalOverride:
    if not isinstance(raw, Mapping) or set(raw) != FEE_KEYS:
        raise _invalid(f"{name} must be exactly {{enabled, value}}", name)
    enabled, value = raw["enabled"], raw["value"]
    if not isinstance(enabled, bool):
        raise _invalid(f"{name}.enabled must be a boolean", name)
    if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
        raise _invalid(f"{name}.value must be a number or null", name)
    try:
        return FiscalOverride(enabled=enabled, value=None if value is None else float(value)).validated(
            name, signed=signed
        )
    except AutoSettingsError as err:
        raise _invalid(str(err), name) from err


def _decode_bands(raw: Any) -> Any:
    """A write's `fee_bands`: `null` for none, else the list of bands, or `invalid_fiscal`."""
    if raw is None:
        return None
    try:
        return fee_bands_from(raw)
    except AutoSettingsError as err:
        raise _invalid(str(err), FEE_BANDS) from err


def decode_grid_tariff(raw: Any) -> tuple[GridTariff, bool]:
    """A write's `grid_tariff`: exactly its three parts and optionally `demand_components`, `power_level`,
    `supplier_markup` and `sell_adjustment`, validated, or `invalid_fiscal`. Also whether the body named the components (absent keeps the
    stored ones); an absent supplier figure decodes as off, and the write keeps the stored one in its place."""
    keys = set(raw) if isinstance(raw, Mapping) else set()
    if not isinstance(raw, Mapping) or keys - OPTIONAL_KEYS != GRID_TARIFF_KEYS:
        raise _invalid(
            f"grid_tariff must be exactly {sorted(GRID_TARIFF_KEYS)} (and optionally {sorted(OPTIONAL_KEYS)})"
        )
    window = None
    if raw["high_load_window"] is not None:
        try:
            window = high_load_window_from(raw["high_load_window"])
        except AutoSettingsError as err:
            raise _invalid(str(err), "high_load_window") from err
    demand: tuple[DemandComponent, ...] = ()
    named = DEMAND_COMPONENTS in keys
    if named:
        try:
            demand = demand_components_from(raw[DEMAND_COMPONENTS])
        except AutoSettingsError as err:
            raise _invalid(str(err), DEMAND_COMPONENTS) from err
    level: PowerLevel | None = None
    if keys and raw.get(POWER_LEVEL) is not None:
        try:
            level = PowerLevel.from_dict(raw[POWER_LEVEL])
        except AutoSettingsError as err:
            raise _invalid(str(err), POWER_LEVEL) from err
    tariff = GridTariff(
        transfer_percent=_decode_fee(raw["transfer_percent"], "transfer_percent"),
        transfer_high=_decode_fee(raw["transfer_high"], "transfer_high"),
        high_load_window=window,
        demand=demand,
        supplier_markup=_decode_fee(raw[SUPPLIER_MARKUP], SUPPLIER_MARKUP)
        if SUPPLIER_MARKUP in keys
        else FiscalOverride(),
        sell_adjustment=_decode_fee(raw[SELL_ADJUSTMENT], SELL_ADJUSTMENT, signed=True)
        if SELL_ADJUSTMENT in keys
        else FiscalOverride(),
        power_level=level,
        fee_bands=_decode_bands(raw[FEE_BANDS]) if FEE_BANDS in keys else None,
        sell_fixed=_decode_fee(raw[SELL_FIXED], SELL_FIXED) if SELL_FIXED in keys else FiscalOverride(),
    )
    try:
        return tariff.validated(), named
    except AutoSettingsError as err:
        raise _invalid(str(err)) from err


def _expected(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise GridTariffRefusal(
            "invalid_number", "expected_write_revision must be a non-negative whole number", "expected_write_revision"
        )
    return raw


def update_grid_tariff(hass: HomeAssistant, charger_id: str, expected_write_revision: Any, body: Any) -> None:
    """Store the grid tariff on the charger's electricity price entry, in place, compare-and-set (see the module).

    Every charger pricing with the entry replans (its revision moves). A tariff equal to the stored one (all off
    equals none stored) passes the compare-and-set and writes nothing: the write counter stays.
    """
    _write_grid_tariff(hass, entry_source_for(hass, charger_id), expected_write_revision, body)


def update_site_grid_tariff(hass: HomeAssistant, site: ConfigEntry, expected_write_revision: Any, body: Any) -> None:
    """`update_grid_tariff` for the electricity price a site reads (`site_price_source`), with or without chargers."""
    _write_grid_tariff(hass, site_price_source(hass, site.entry_id), expected_write_revision, body)


def _write_grid_tariff(hass: HomeAssistant, source: PriceSource | None, expected_write_revision: Any, body: Any) -> None:
    expected = _expected(expected_write_revision)
    tariff, demand_named = decode_grid_tariff(body)
    if source is None or source.entry_id is None:
        raise GridTariffRefusal(ERROR_NO_PRICE_ENTRY, "No electricity price entry applies here")
    entry = hass.config_entries.async_get_entry(source.entry_id)
    if entry is None:
        raise GridTariffRefusal(ERROR_NO_PRICE_ENTRY, "The electricity price entry is gone")
    if expected != source.write_revision:
        raise GridTariffRefusal(
            "revision_conflict", f"the electricity price is at write {source.write_revision}, not {expected}"
        )
    stored = source.overrides.grid_tariff or GridTariff()
    if not demand_named:
        # A writer that does not know the demand charge leaves it as stored.
        tariff = replace(tariff, demand=stored.demand)
    else:
        # A part written without its peak rules takes the area's household capacity tariff's (Belgium, Austria).
        area = source.overrides.area_id
        tariff = replace(tariff, demand=tuple(with_area_rules(component, area) for component in tariff.demand))
    if not isinstance(body, Mapping) or POWER_LEVEL not in body:
        # A writer that does not know the power level (an app before it) leaves it as stored.
        tariff = replace(tariff, power_level=stored.power_level)
    for name in (*SUPPLIER_FEES, FEE_BANDS, SELL_FIXED):
        if not isinstance(body, Mapping) or name not in body:
            # Likewise a writer that does not know the supplier's figures, the fee bands or the fixed sell price (an
            # app or card before them).
            tariff = replace(tariff, **{name: getattr(stored, name)})
    if tariff == stored:
        # The tariff as stored (nothing stored reads as all off): nothing to write, and no replan.
        return
    try:
        async_write_price_entry(
            hass, entry, replace(source.overrides, grid_tariff=tariff), expected_write_revision=expected
        )
    except AutoSettingsError as err:
        raise GridTariffRefusal(err.code, str(err)) from err


async def async_webhook_update_grid_tariff(
    hass: HomeAssistant, entry: ConfigEntry, payload: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """`update_grid_tariff {expected_write_revision, grid_tariff}` over the webhook, for its own charger. Returns
    `(http_status, body)`: 200, 400 for a bad body or no price entry, 409 for a conflict."""
    refusal: GridTariffRefusal | None = None
    try:
        update_grid_tariff(hass, entry.entry_id, payload.get("expected_write_revision"), payload.get("grid_tariff"))
    except GridTariffRefusal as refused:
        refusal = refused
    body = {
        "ok": refusal is None,
        "error": None if refusal is None else refusal.code,
        "field_errors": []
        if refusal is None or refusal.field is None
        else [{"field": refusal.field, "code": ERR_INVALID_VALUE}],
        "grid_tariff": serialize_grid_tariff(capture_grid_tariff(hass, entry.entry_id), can_act=True),
    }
    if refusal is None:
        return 200, body
    return (409 if refusal.code == "revision_conflict" else 400), body


@websocket_api.websocket_command(
    {
        vol.Required("type"): "spotnav/update_grid_tariff",
        # One of the two: a charger, or (a home with or without chargers) a site.
        vol.Optional("charger_id"): str,
        vol.Optional("site_id"): str,
        vol.Required("expected_write_revision"): object,
        vol.Required("grid_tariff"): object,
    }
)
@websocket_api.async_response
async def websocket_update_grid_tariff(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """The grid tariff of the charger's (or the site's) electricity price entry, replaced (see the module)."""
    if not is_admin(connection):
        connection.send_error(msg["id"], ERROR_NOT_ADMIN, "Only administrators can change the electricity price")
        return
    if "site_id" in msg:
        site, code = lookup_site(hass, msg["site_id"], require_loaded=False)
        if site is None:
            connection.send_error(msg["id"], code or ERROR_NO_PRICE_ENTRY, "Not a site")
            return
        try:
            update_site_grid_tariff(hass, site, msg["expected_write_revision"], msg["grid_tariff"])
        except GridTariffRefusal as refusal:
            connection.send_error(msg["id"], refusal.code, refusal.message)
            return
        connection.send_result(
            msg["id"],
            {"ok": True, "grid_tariff": serialize_grid_tariff(capture_site_grid_tariff(hass, site), can_act=True)},
        )
        return
    if "charger_id" not in msg:
        connection.send_error(msg["id"], ERROR_CHARGER_REQUIRED, "A charger_id or a site_id is required")
        return
    charger, failure = lookup_charger(hass, msg["charger_id"], require_loaded=False)
    if failure is not None or charger is None:
        connection.send_error(msg["id"], failure or ERROR_NOT_ADMIN, "Not a charger")
        return
    try:
        update_grid_tariff(hass, charger.entry_id, msg["expected_write_revision"], msg["grid_tariff"])
    except GridTariffRefusal as refusal:
        connection.send_error(msg["id"], refusal.code, refusal.message)
        return
    connection.send_result(
        msg["id"],
        {"ok": True, "grid_tariff": serialize_grid_tariff(capture_grid_tariff(hass, charger.entry_id), can_act=True)},
    )


@callback
def async_setup_grid_tariff_api(hass: HomeAssistant) -> None:
    """Register the command once for the domain."""
    websocket_api.async_register_command(hass, websocket_update_grid_tariff)
