"""Hybrid mode's execution glue.

`planning/hybrid_plan.py` is the pure core (`plan_hybrid`, `needs_replan`). This module supplies
what it needs from Home Assistant for one charger, once per Auto calculation: the forecast, the
same price slots and departure the cheapest planner resolves, `max_charge_kw` and `solar_start_w`
from the charger's configuration, and the diagnostics the site sensor reads back.

The sun and the house the plan counts on are the site's (`hybrid_inputs`): the forecast as the battery
plan reads it, corrected once the site's correction has learnt, and the house's learnt whole load per
hour, the two figures the expected solar surplus is made of (`site/surplus_forecast.py`). A site that
has learnt neither is planned as before, on the forecast as read less the flat baseline.

Replanning: `auto_controller._compute` already recalculates on the existing triggers.
`hybrid_needs_replan` only decides when to log a "plan changed" line (`HYBRID_LOG_TOKEN`); it does
not gate the calculation, because `grid_kwh` is cheap and pure and the executor skips installs that
change nothing.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..const import CONF_SOLAR_FORECAST_ENTRIES, DEFAULT_MIN_CURRENT_A
from ..planning.auto_settings import AutoSettings
from ..planning.grid_voltage import voltage_between_phases_v
from ..planning.phases import effective_phases
from ..planning.hybrid_forecast import async_read_forecast_wh, ForecastReadResult, own_forecast_read
from ..planning.hybrid_plan import (
    CONFIDENCE_CORRECTED,
    CONFIDENCE_RAW,
    HybridConfig,
    HybridResult,
    HybridState,
    needs_replan,
    plan_hybrid,
    PriceSlot,
)
from ..planning.planner import (
    departure_for,
    effective_minor_per_kwh,
    first_start_for,
    FiscalChoice,
    HORIZON_HOURS,
    planning_slots,
    power_kw,
    STEP_MINUTES,
)
from ..pricing.relay_contract import PriceDocument
from ..runtime import charger_data
from ..site.site_capacity_controller import SiteCapacityController
from .solar_execution import site_controller_for_charger


_LOGGER = logging.getLogger(__name__)

#: Greppable token carried by every hybrid log line (cf. `solar_execution.SOLAR_SURPLUS_LOG_TOKEN`).
HYBRID_LOG_TOKEN: Final = "HYBRID"

#: The sun the plan counted on (`HybridInputs.sun`): the forecast as read, or as the site's correction corrected it.
SUN_RAW: Final = "raw"
SUN_CORRECTED: Final = "corrected"
#: The house the plan counted on (`HybridInputs.house`): the site's learnt whole load per hour, or the flat baseline.
HOUSE_LEARNT: Final = "learnt"
HOUSE_ASSUMED: Final = "assumed"


@dataclass(frozen=True, slots=True)
class HybridInputs:
    """The sun and the house a hybrid plan counts on, and which they are (`hybrid_inputs`)."""

    #: The solar forecast, Wh per UTC hour; `None` without a readable source.
    sun_wh: dict[datetime, float] | None = None
    #: The house's expected load, W per UTC hour; an hour left out is reckoned at the flat baseline.
    house_w: Mapping[datetime, float] = field(default_factory=dict)
    #: `SUN_RAW` or `SUN_CORRECTED`; `None` without a forecast.
    sun: str | None = None
    #: `HOUSE_LEARNT` or `HOUSE_ASSUMED`; `None` without a forecast.
    house: str | None = None
    #: The trust that goes with `sun` (`hybrid_plan.CONFIDENCE_RAW`, `CONFIDENCE_CORRECTED`).
    confidence: float = CONFIDENCE_RAW


def hybrid_inputs(
    site: SiteCapacityController | None,
    forecast_wh: dict[datetime, float] | None,
    now: datetime,
    *,
    own: bool = False,
) -> HybridInputs:
    """What a hybrid plan counts on, from the forecast as read (`forecast_wh`) and the site's learnt figures.

    The sun is the battery plan's (`battery.plan_runtime.corrected_solar_wh`): corrected once the site's correction
    has learnt, with the higher trust, and as read until then. The trust goes by the correction's status, as the
    battery plan's sun does: a kind of hour (clear, cloudy) it has not learnt yet passes through at factor 1 under
    the same trust. The house is the expected solar surplus's (`SiteHouseForecast.surplus_house_by_hour`): the whole
    load's median per hour, for the hours the profile knows; none of it on a site without the whole load, which keeps
    the flat baseline. Without a site the forecast is counted as read, and so it is when the site's figures cannot be
    read: a car's plan never fails for want of them.

    `own`: the forecast is SpotNav's own (`hybrid_forecast.own_forecast_read`). It is counted as made, never
    corrected (the correction is learnt against a provider's forecast), at the raw trust.
    """
    from ..battery.plan_runtime import (  # noqa: PLC0415 - it imports the site
        SOLAR_CORRECTED,
        SOLAR_RAW,
        corrected_solar_wh,
    )

    if forecast_wh is None:
        return HybridInputs()
    as_read = HybridInputs(sun_wh=forecast_wh, sun=SUN_RAW, house=HOUSE_ASSUMED)
    if site is None:
        return as_read
    try:
        if own:
            sun_wh, basis = forecast_wh, SOLAR_RAW
        else:
            correction = site.solar_correction
            sun_wh, basis = corrected_solar_wh(
                forecast_wh,
                correction.state,
                observed_max_kwh=correction.observed_max_kwh,
                array_kwp=correction.array_kwp,
            )
        # Empty with a reason where the site has no whole load, or no median made lately.
        house_kw, _reason = site.house_forecast.surplus_house_by_hour(now)
    except Exception:  # noqa: BLE001 - without the learnt figures the plan is the one before
        _LOGGER.debug("%s: the site's learnt sun and house could not be read", HYBRID_LOG_TOKEN, exc_info=True)
        return as_read
    corrected = basis == SOLAR_CORRECTED
    learnt = bool(house_kw)
    return HybridInputs(
        sun_wh=sun_wh,
        house_w={start: kw * 1000.0 for start, kw in house_kw.items()} if learnt else {},
        sun=SUN_CORRECTED if corrected else SUN_RAW,
        house=HOUSE_LEARNT if learnt else HOUSE_ASSUMED,
        confidence=CONFIDENCE_CORRECTED if corrected else CONFIDENCE_RAW,
    )


@dataclass(frozen=True, slots=True)
class HybridChargerState:
    """One charger's latest hybrid diagnostics, for the site sensor's `hybrid` attribute
    (the counterpart of `solar_execution.SolarExecutionState`).
    """

    enabled: bool
    state: HybridState
    reason: str
    grid_kwh: float
    credit_kwh: float
    forecast_credit_kwh: float
    slack_kwh: float
    plan_window_active: bool
    forecast_sources: tuple[str, ...]
    #: When the credited sun is expected (`HybridResult.sun_start`/`sun_end`), `None` when not known.
    sun_start: datetime | None = None
    sun_end: datetime | None = None
    #: The sun and the house the plan counted on and the trust it gave the sun (`HybridInputs`); `None` without a
    #: forecast.
    sun: str | None = None
    house: str | None = None
    confidence: float | None = None


def hybrid_state(hass: HomeAssistant, charger_entry_id: str) -> HybridChargerState | None:
    """The latest `HybridChargerState`, or `None` when nothing was computed or the
    strategy is not `hybrid` (see `clear_hybrid_state`).
    """
    data = charger_data(hass, charger_entry_id)
    return None if data is None else data.hybrid_state


def clear_hybrid_state(hass: HomeAssistant, charger_entry_id: str) -> None:
    """Drop this charger's hybrid diagnostics and replan memory when its strategy is not
    `hybrid`, so it reads as "nothing observed". Idempotent.
    """
    data = charger_data(hass, charger_entry_id)
    if data is not None:
        data.hybrid_state = None
        data.hybrid_memory = None


@dataclass(frozen=True, slots=True)
class ReplanMemory:
    """The previous cycle's inputs and outcome, compared by `hybrid_needs_replan`.
    `forecast_wh` (the sun as the plan counted on it) and `house_w` (the house's learnt hours) are
    compared by value; two reads that found nothing (`None == None`) are not a forecast change.
    """

    remaining_need_kwh: float
    forecast_wh: dict[datetime, float] | None
    state: HybridState
    house_w: Mapping[datetime, float] = field(default_factory=dict)


def hybrid_needs_replan(
    previous: ReplanMemory | None, current: ReplanMemory, config: HybridConfig
) -> bool:
    """Whether this cycle's hybrid facts differ enough from the last to count as a replan.

    The first evaluation always counts. Otherwise: delivered energy moved the need by at least
    `config.replan_step_kwh`; the forecast changed (new reading, source appearing or disappearing, other
    numbers, the sun's or the house's); or the state changed *into* `last_call`.
    """
    if previous is None:
        return True
    if needs_replan(previous.remaining_need_kwh, current.remaining_need_kwh, config):
        return True
    if previous.forecast_wh != current.forecast_wh or previous.house_w != current.house_w:
        return True
    return current.state == "last_call" and previous.state != "last_call"  # noqa: E501


@dataclass(frozen=True, slots=True)
class HybridPlanOutcome:
    """One cycle's hybrid planning outcome, for `auto_controller._compute` to act on."""

    result: HybridResult
    departure: datetime
    sources_read: tuple[str, ...]
    replanned: bool
    #: The sun and the house the result was planned on.
    inputs: HybridInputs = field(default_factory=HybridInputs)


def charge_power_limits(
    hass: HomeAssistant, charger_entry_id: str, settings: AutoSettings, *, sun: bool = False
) -> tuple[float, float]:
    """The charger's planned power (kW) and the least power a charge can start at (W), as hybrid reckons the sun.

    The start power is the site's minimum current for the charger (a DC charger's is its lowest power), raised to the
    charger's own start minimum (a profile may set it above 6 A, a DC charger's is its floor); without a site, the
    default minimum, raised the same way. With `sun` (the sun a plan counts on, never what bounds a learned power or
    a car's limit) a charger on its own solar regulation that starts on one phase by itself (a zappi set to one phase
    or to automatic) is reckoned at one phase's minimum: 1.4 kW in place of 4.1 kW.
    """
    site = site_controller_for_charger(hass, charger_entry_id)
    amps = settings.amps if settings.amps is not None else 0
    phases = effective_phases(hass, charger_entry_id)
    voltage_ll = voltage_between_phases_v(hass, charger_entry_id)
    max_charge_kw = power_kw(amps, phases, voltage_ll)
    if site is not None:
        # 6 A, or a DC charger's lowest power as a current per phase (`SiteCapacityController.charger_min_current_a`).
        min_current_a = site.charger_min_current_a(charger_entry_id)
    else:
        # No site: hybrid still runs (no readable forecast makes it plain cheapest) but needs some
        # `solar_start_w` to build a valid `HybridConfig`.
        min_current_a = DEFAULT_MIN_CURRENT_A
    data = charger_data(hass, charger_entry_id)
    start_phases = phases
    if data is not None:
        min_current_a = max(min_current_a, data.controller.adapter.min_start_current_a)
        if sun:
            start_phases = min(phases, data.controller.own_solar_start_phases() or phases)
    return max_charge_kw, power_kw(min_current_a, start_phases, voltage_ll) * 1000.0


async def async_plan_hybrid(
    hass: HomeAssistant,
    charger_entry_id: str,
    settings: AutoSettings,
    *,
    documents: tuple[PriceDocument, ...],
    tz: str,
    currency: str,
    fiscal: FiscalChoice,
    now: datetime,
    remaining_need_kwh: float,
    delivered_energy_trustworthy: bool = True,
    remember: bool = True,
) -> HybridPlanOutcome:
    """Turn `remaining_need_kwh` into `grid_kwh` for this charger over the *same* price slots and
    departure the cheapest planner would use.

    `delivered_energy_trustworthy` is `False` when a `manual_kwh` charger has no reliable energy-register
    signal, so the need is not reduced for energy already delivered. Crediting forecast sun against it
    could hold back grid energy for a car nearer done than it looks, so the forecast is then not read at
    all (`no_forecast`).

    The forecast is counted as the site has learnt it (`hybrid_inputs`): the corrected sun with its trust, and the
    house's learnt load per hour in place of the flat baseline.

    `remember=False` (a preview) leaves the charger's replan memory as it was.
    """
    site = site_controller_for_charger(hass, charger_entry_id)
    if not delivered_energy_trustworthy:
        forecast_read = ForecastReadResult(wh_hours=None, sources_read=())
    else:
        entries: list[str] = list(
            (site.config.get(CONF_SOLAR_FORECAST_ENTRIES) if site is not None else None) or []
        )
        forecast_read = await async_read_forecast_wh(hass, entries, site=site)
    inputs = hybrid_inputs(site, forecast_read.wh_hours, now, own=own_forecast_read(forecast_read))

    max_charge_kw, solar_start_w = charge_power_limits(hass, charger_entry_id, settings, sun=True)

    if documents:
        if settings.departure_enabled:
            departure = departure_for(documents, now=now, tz=tz, departure=settings.departure)
        else:
            # No deadline: mirror `calculate_plan`'s no-deadline geometry (24-hour horizon from the
            # first usable slot) so there is a window to plan a safety margin against.
            departure = first_start_for(documents, now=now, tz=tz) + timedelta(hours=HORIZON_HOURS)
        slots = planning_slots(documents, currency=currency, timezone=tz)
        price_slots = tuple(
            PriceSlot(
                start=slot.start,
                duration_s=STEP_MINUTES * 60.0,
                price=effective_minor_per_kwh(slot.local_major_per_kwh, fiscal, slot.start),
            )
            for slot in slots
        )
    else:
        # No price documents: `_compute` gates on this earlier, but this function stays total;
        # empty `price_slots` is `plan_hybrid`'s `no_price_data` state, not a crash.
        departure = now
        price_slots = ()

    config = HybridConfig(solar_start_w=solar_start_w, confidence=inputs.confidence)
    result = plan_hybrid(
        now=now,
        departure=departure,
        remaining_need_kwh=remaining_need_kwh,
        max_charge_kw=max_charge_kw,
        config=config,
        price_slots=price_slots,
        forecast_wh=inputs.sun_wh,
        house_w=inputs.house_w,
    )

    data = charger_data(hass, charger_entry_id)
    previous = None if data is None else data.hybrid_memory
    current = ReplanMemory(
        remaining_need_kwh=remaining_need_kwh, forecast_wh=inputs.sun_wh, state=result.state, house_w=inputs.house_w
    )
    replanned = hybrid_needs_replan(previous, current, config)
    if data is not None and remember:
        data.hybrid_memory = current

    return HybridPlanOutcome(
        result=result,
        departure=departure,
        sources_read=forecast_read.sources_read,
        replanned=replanned,
        inputs=inputs,
    )


def log_hybrid_decision(charger_entry_id: str, outcome: HybridPlanOutcome, *, plan_window_active: bool) -> None:
    """INFO, once per real change (`outcome.replanned`), under the token `HYBRID`."""
    if not outcome.replanned:
        return
    result = outcome.result
    _LOGGER.debug(
        "%s charger %s: state=%s reason=%s grid_kwh=%.3f credit_kwh=%.3f forecast_credit_kwh=%.3f "
        "slack_kwh=%.3f plan_window_active=%s sources=%s sun=%s house=%s confidence=%s",
        HYBRID_LOG_TOKEN,
        charger_entry_id,
        result.state,
        result.reason,
        result.grid_kwh,
        result.credit_kwh,
        result.forecast_credit_kwh,
        result.slack_kwh,
        plan_window_active,
        outcome.sources_read,
        outcome.inputs.sun,
        outcome.inputs.house,
        # No forecast read: no sun counted, so no confidence in it either (as the stored state says it).
        None if outcome.inputs.sun is None else outcome.inputs.confidence,
    )


def record_hybrid_state(
    hass: HomeAssistant,
    charger_entry_id: str,
    outcome: HybridPlanOutcome,
    *,
    plan_window_active: bool,
) -> None:
    """Publish this cycle's `HybridChargerState` for the site sensor and log the decision
    when it changed. Fresh every cycle, regardless of `outcome.replanned`.
    """
    result = outcome.result
    data = charger_data(hass, charger_entry_id)
    if data is not None:
        data.hybrid_state = HybridChargerState(
            enabled=True,
            state=result.state,
            reason=result.reason,
            grid_kwh=result.grid_kwh,
            credit_kwh=result.credit_kwh,
            forecast_credit_kwh=result.forecast_credit_kwh,
            slack_kwh=result.slack_kwh,
            plan_window_active=plan_window_active,
            forecast_sources=outcome.sources_read,
            sun_start=result.sun_start,
            sun_end=result.sun_end,
            sun=outcome.inputs.sun,
            house=outcome.inputs.house,
            confidence=None if outcome.inputs.sun is None else outcome.inputs.confidence,
        )
    log_hybrid_decision(charger_entry_id, outcome, plan_window_active=plan_window_active)


def record_satisfied_state(hass: HomeAssistant, charger_entry_id: str) -> None:
    """Record `plan_hybrid`'s `satisfied` result for a charger whose remaining need is already known
    to be `<= 0`, without calling `async_plan_hybrid`.

    Callers: the target-SoC "already at target" short-circuit, and `manual_kwh` once delivered energy
    covers the request.
    """
    result = HybridResult(
        grid_kwh=0.0,
        credit_kwh=0.0,
        forecast_credit_kwh=0.0,
        slack_kwh=0.0,
        state="satisfied",
        reason="satisfied_need_met",
    )
    outcome = HybridPlanOutcome(
        result=result, departure=dt_util.utcnow(), sources_read=(), replanned=True
    )
    record_hybrid_state(hass, charger_entry_id, outcome, plan_window_active=False)
