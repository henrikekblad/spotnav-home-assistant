"""The site's soft ceiling under its demand charge, in shadow (plan v3_power_tariff §3, step 4): S_h and λ_h for the
next `HORIZON_H` hours, worked out from the month's measured peaks and the house's own forecast
(`planning/demand_cost.py`). No planner reads it yet: it is shown in the diagnostics and the house answer, and once a
day the debug log says what the plans as made would cost against it.

* **Inputs.** The demand-charge parts of the site's electricity price (`site_demand_components`, holidays set), the
  month's hours the tracker keeps (each at its floor, `demand_cost.part_cost`), the house's history (the tracker's
  two months, `HourMean.house_kw`: the import less the chargers) and the house forecast the import target counts on
  without the heat relay's change (`SiteHouseForecast.plan_kw_by_hour(heat=False)`), taken down to its
  `PREDICTED_QUANTILE` (p25) with the house forecast's learnt error band at that quantile (while no band is learnt,
  the forecast itself), plus the cars' installed plans (`with_cars`): a fixed load the battery plan never moves, so
  a day a car will charge into its peak anyway is known as such and its hours are not shaved for nothing. Beyond
  the forecast, the cars' charges their weekday habit predicts (`planning/car_days.py`, from the session store's
  charges of the last four weeks, each plugged in to the charger's daily departure) at the least power each must
  take in the counted hours.
* **Hours.** The running hour on, `HORIZON_H` of them, within the running month only: a later month's hours start
  from nothing and get their ceiling once it begins (`threshold` is the month's).
* **Refreshed** when the inputs move: a new hour, a completed hour, a new house forecast, a change of the cars'
  plans or of the parts (`SiteDemandCeiling.refresh`, from the site's measurement tick); never more than once per
  hour otherwise.
* **The plans against it** (`plan_cost`): per day of the horizon, the highest hour of what the plans as made import
  (the house forecast as the plans count on it, the cars' installed plans and the battery's planned grid charge, in
  shadow) among the hours with a ceiling, and what raising the day's peak there would cost (`raise_cost`). Logged
  once per local day in the site's change log (`demand_ceiling`), kept for the debug bundle.

* **Month start** (`ceiling_state`): in a month's first days T is never below most of last month's house peak
  (`demand_cost.month_start_floor`, plan power_tariff_3_1_design §3.5, kept by the owner's decision of 2026-12-04).
* **Don't add acts** (`acting`, plan power_tariff_3_1_design §3.6, the owner's decisions of 2026-12-04): once the
  site's demand parts have been priced for `ACT_AFTER_DAYS` days (`priced_since`, kept in the site's store: set when a
  priced part is first seen, and again whenever a part is added, so a site that adds a price starts a fresh two weeks;
  a site priced before the date was kept counts from the first time it is seen) and the site has as many days of its
  own measured hours (the house forecast has learnt by then). The soft level the live hold keeps the running hour (or
  quarter) under is then `soft_level_kw`: S'_h = max(S_h, the house's own forecast), lifted to the running day's peak
  so far (room up to a peak the day already has is free), in hours a priced part counts.
* **Parts with one peak a month stay in shadow** (Flanders, Austria, an "alternativ" day/night tariff: `top_n` 1): one
  peak a month is a single bet the forecast can lose, and the backtest found no way to make it pay on every month
  (plans/power_tariff_backtest_b2.md). A site with such a priced part never acts; its plans and reviews still run.

* **The car's ceiling** (`car_inputs`): the same ceiling made without the asking charger's own installed plan (its
  plan is what is being made), with the house's forecast as the car's plan counts on it and the other cars' plans per
  hour, for the car's plan under the ceiling in shadow (`planning/car_demand.py`). Made again only when the site's
  ceiling or the other cars' plans moved (one per charger kept): it runs on the event loop, beside every plan.

Until don't add acts, nothing here decides anything a charger, battery or heat pump is told.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import json
import logging
from typing import Any, Final

from homeassistant.helpers.storage import Store

from .. import time_zones
from ..planning.auto_settings import DemandComponent
from ..planning.car_days import Charge, plugged_window, predicted_charges, WEEKS
from ..planning.car_demand import CarCeiling
from ..planning.demand_charge import hour_start, HourMean, month_of
from ..planning.demand_cost import (
    day_kind,
    history_hour_profile,
    HourCeiling,
    month_start_floor,
    noadd_ceiling,
    part_cost,
    PartCost,
    PREDICTED_QUANTILE,
    raise_cost,
    soft_ceiling,
)

_LOGGER = logging.getLogger(__name__)

#: How many hours ahead the ceiling is worked out, the running one included.
HORIZON_H: Final = 48
HOUR: Final = timedelta(hours=1)
#: Days of the site's own measured hours (not read from Home Assistant's statistics) before don't add acts.
ACT_AFTER_DAYS: Final = 14
#: Why don't add does not act yet (`SiteDemandCeiling.acting_reason`).
SHADOW_NO_CEILING: Final = "no_ceiling"
SHADOW_LEARNING: Final = "learning"
#: The parts were priced (or a part added) less than `ACT_AFTER_DAYS` days ago (`priced_since`).
SHADOW_NEW_PRICE: Final = "new_price"
#: A priced part bills one peak a month (`top_n` 1): shadow only in 3.1.
SHADOW_TOP_ONE: Final = "top_one"
#: The site's store of `priced_since` and the parts it was set for.
STORE_VERSION: Final = 1


@dataclass(frozen=True, slots=True)
class CeilingState:
    """The site's soft ceiling at one moment (see the module)."""

    made_at: datetime
    month: tuple[int, int]
    parts: tuple[PartCost, ...]
    #: Per hour start (UTC) with a priced part counting it: S_h (kW) and λ_h (the area's major unit per kW).
    hours: Mapping[datetime, HourCeiling]
    #: The house forecast the predicted peaks were taken from (kW, at `PREDICTED_QUANTILE`, the cars' plans added),
    #: and whether a learnt band took it down to that quantile.
    house: Mapping[datetime, float]
    band: bool
    #: The cars' charges predicted beyond the forecast (`planning/car_days.py`).
    charges: tuple[Charge, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "made_at": self.made_at.isoformat(),
            "month": f"{self.month[0]:04d}-{self.month[1]:02d}",
            "house_quantile": PREDICTED_QUANTILE,
            "band": "learnt" if self.band else "learning",
            "parts": [_part_dict(part) for part in self.parts],
            "car_charges": [charge.as_dict() for charge in self.charges],
            # Per hour: [start, S_h (kW), λ_h (per kW)].
            "hours": [
                [start.isoformat(), round(ceiling.kw, 3), round(ceiling.price, 3)]
                for start, ceiling in sorted(self.hours.items())
            ],
        }


def _part_dict(part: PartCost) -> dict[str, Any]:
    return {
        **part.component.as_dict(),
        "marginal": round(part.marginal, 3),
        "threshold_kw": None if part.threshold_kw is None else round(part.threshold_kw, 3),
        "free_kw": None if part.free_kw is None else round(part.free_kw, 3),
        "measured": {day.isoformat(): round(kw, 3) for day, kw in sorted(part.measured.items())},
        "predicted": {day.isoformat(): round(kw, 3) for day, kw in sorted(part.predicted.items())},
    }


def horizon(now: datetime, tz: str) -> list[datetime]:
    """The hour starts from the running one on, `HORIZON_H` of them, within the running month."""
    first = hour_start(now, tz)
    month = month_of(first, tz)
    return [start for start in (first + HOUR * offset for offset in range(HORIZON_H)) if month_of(start, tz) == month]


def ceiling_state(
    components: Sequence[DemandComponent],
    month_hours: Sequence[HourMean],
    history: Sequence[HourMean],
    house_by_hour: Mapping[datetime, float],
    now: datetime,
    tz: str,
    *,
    band: bool = False,
    charges: Sequence[Charge] = (),
) -> CeilingState:
    """The soft ceiling over the horizon from the parts, the month's hours, the house's history, its forecast at
    `PREDICTED_QUANTILE` and the cars' predicted `charges` (see the module). Pure."""
    parts = tuple(
        part_cost(
            component, month_hours, house_by_hour, history, now, tz, charges,
            start_floor_kw=month_start_floor(component, history, now, tz),
        )
        for component in components
    )
    starts = horizon(now, tz)
    return CeilingState(
        made_at=now,
        month=month_of(hour_start(now, tz), tz),
        parts=parts,
        hours=soft_ceiling(parts, starts, tz),
        house=dict(house_by_hour),
        band=band,
        charges=tuple(charges),
    )


@dataclass(frozen=True, slots=True)
class DayCost:
    """One day of the horizon: the plans' highest import among its hours with a ceiling, and what it would cost."""

    day: date
    at: datetime
    peak_kw: float
    ceiling_kw: float
    price: float
    cost: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "date": self.day.isoformat(),
            "at": self.at.isoformat(),
            "peak_kw": round(self.peak_kw, 3),
            "ceiling_kw": round(self.ceiling_kw, 3),
            "price": round(self.price, 3),
            "cost": round(self.cost, 2),
        }


def plan_cost(
    ceilings: Mapping[datetime, HourCeiling], planned_kw: Callable[[datetime], float | None], tz: str
) -> list[DayCost]:
    """Per local day, the hour with a ceiling where the plans' import (`planned_kw`, `None`: not known) raises the
    day's peak the most, and what that costs (0 when it stays under). Days without a known hour are left out."""
    zone = time_zones.require_zone(tz)
    best: dict[date, DayCost] = {}
    for start, ceiling in sorted(ceilings.items()):
        kw = planned_kw(start)
        if kw is None:
            continue
        day = start.astimezone(zone).date()
        cost = raise_cost(ceiling, kw)
        found = best.get(day)
        if found is None or (cost, kw - ceiling.kw) > (found.cost, found.peak_kw - found.ceiling_kw):
            best[day] = DayCost(day, start, kw, ceiling.kw, ceiling.price, cost)
    return [best[day] for day in sorted(best)]


def with_cars(
    by_hour: Mapping[datetime, float], windows: Sequence[tuple[datetime, datetime, float]]
) -> dict[datetime, float]:
    """The house forecast per hour with the cars' planned charge in that hour added (`(start, end, kW)` windows)."""
    from ..battery.plan_shadow import car_kw_in  # noqa: PLC0415 - it imports the battery plan

    if not windows:
        return dict(by_hour)
    return {start: kw + car_kw_in(start, start + HOUR, windows) for start, kw in by_hour.items()}


def p25_house(
    by_hour: Mapping[datetime, float], low: Callable[[float, datetime], float] | None
) -> dict[datetime, float]:
    """The forecast at its low quantile where a band is learnt (`low(value, start)`), else as it is."""
    if low is None:
        return dict(by_hour)
    return {start: low(kw, start) for start, kw in by_hour.items()}


@dataclass(slots=True)
class SiteDemandCeiling:
    """The soft ceiling kept for one site (see the module). `site` is its `SiteCapacityController`."""

    site: Any
    state: CeilingState | None = None
    #: Why there is none (`no_parts`, `failed`), `None` while there is one.
    reason: str | None = "not_made"
    _key: Any = None
    _logged_day: date | None = None
    last_cost: list[DayCost] = field(default_factory=list)
    #: The cars' predicted charges, made once per hour start (`_predicted_charges`).
    _charges: tuple[datetime, tuple[Charge, ...]] | None = None
    #: Per charger, the ceiling made without its own installed plan and what it was made from (`_car_inputs`).
    _without: dict[str, tuple[Any, CeilingState]] = field(default_factory=dict)
    #: Whether don't add acts (`acting`), and why not while it does not.
    acting: bool = False
    acting_reason: str | None = SHADOW_NO_CEILING
    #: S'_h per priced hour of the ceiling (`demand_cost.noadd_ceiling` on the house's own forecast), kW.
    soft: dict[datetime, float] = field(default_factory=dict)
    #: Since when the site's demand parts have been priced as they are (a part added starts it again), and the parts
    #: it was set for (`priced_keys`); kept in the site's store (`async_load`).
    priced_since: datetime | None = None
    priced_parts: tuple[str, ...] = ()
    _store: Any = None
    #: The kinds of failure already told at WARNING (`_failed`): later ones of the same kind at DEBUG.
    _warned: set[str] = field(default_factory=set)

    def _failed(self, kind: str, text: str) -> None:
        """A failure on a path that turns don't add off (the safe side): one WARNING with the traceback per kind,
        then DEBUG, so a bug never leaves it off without a trace while the card says what it last said."""
        if kind in self._warned:
            _LOGGER.debug("SpotNav site demand ceiling: %s", text, exc_info=True)
            return
        self._warned.add(kind)
        _LOGGER.warning("SpotNav site demand ceiling: %s; the demand charge's hold does nothing meanwhile", text,
                        exc_info=True)

    async def async_load(self) -> None:
        """Read `priced_since` from the site's store. A site with nothing stored (priced before it was kept) counts
        from the first time its parts are seen priced."""
        from ..const import DOMAIN  # noqa: PLC0415

        self._store = Store(self.site.hass, STORE_VERSION, f"{DOMAIN}.demand_priced.{self.site.entry_id}")
        raw = await self._store.async_load()
        if not isinstance(raw, dict):
            return
        since = raw.get("since")
        try:
            self.priced_since = None if since is None else datetime.fromisoformat(since)
        except (TypeError, ValueError):
            self.priced_since = None
        if self.priced_since is not None and self.priced_since.tzinfo is None:
            # Never written so: a date without its zone would fail every refresh against an aware now.
            self.priced_since = None
        parts = raw.get("parts")
        self.priced_parts = tuple(str(part) for part in parts) if isinstance(parts, list) else ()

    @staticmethod
    async def async_remove_stored(hass: Any, entry_id: str) -> None:
        """The site is gone for good: forget when its parts were priced."""
        from ..const import DOMAIN  # noqa: PLC0415

        await Store(hass, STORE_VERSION, f"{DOMAIN}.demand_priced.{entry_id}").async_remove()

    def _note_priced(self, components: Sequence[DemandComponent], now: datetime) -> None:
        """Start `priced_since` again where a priced part is new (none before, or one added). A moment without one (a
        price entry not set up, or disabled for a moment) keeps the date and the parts: nothing acts meanwhile, and
        the same parts back do not start the 14 days again."""
        keys = priced_keys(components)
        if not keys or (keys == self.priced_parts and self.priced_since is not None):
            return
        if self.priced_since is None or set(keys) - set(self.priced_parts):
            self.priced_since = now
        self.priced_parts = keys
        if self._store is not None:
            self._store.async_delay_save(
                lambda: {
                    "since": None if self.priced_since is None else self.priced_since.isoformat(),
                    "parts": list(self.priced_parts),
                },
                1.0,
            )

    def refresh(self, now: datetime) -> CeilingState | None:
        """Work the ceiling out again when its inputs moved (see the module). Never raises."""
        try:
            return self._refresh(now)
        except Exception:  # noqa: BLE001 - a shadow figure never disturbs the site
            self._failed("refresh", "could not be worked out")
            self.state, self.reason, self._key = None, "failed", None
            self.acting, self.acting_reason, self.soft = False, SHADOW_NO_CEILING, {}
            return None

    def _refresh(self, now: datetime) -> CeilingState | None:
        from ..pricing.price_source import site_demand_components  # noqa: PLC0415 - it imports the planner

        site = self.site
        tracker = site.demand.tracker
        tz = tracker.tz
        components = site_demand_components(site.hass, site.entry_id)
        forecast = site.house_forecast
        made = getattr(getattr(forecast, "forecast", None), "made_at", None)
        windows = _car_windows(site)
        charges = self._predicted_charges(now, tz)
        key = (components, hour_start(now, tz), len(tracker.hours), made, tuple(windows), charges, tz)
        if key == self._key:
            return self.state
        self._key = key
        self._note_priced(components, now)
        if not components:
            self.state, self.reason = None, "no_parts"
            self._judge(now)
            return None
        self.state = self._make(components, windows, charges, now)
        self.reason = None
        self._judge(now)
        self._log_day(now)
        return self.state

    def _judge(self, now: datetime) -> None:
        """Whether don't add acts (see the module), and S'_h per priced hour while it does."""
        state = self.state
        priced = {} if state is None else {start: c for start, c in state.hours.items() if c.price > 0}
        if not priced:
            self.acting, self.acting_reason, self.soft = False, SHADOW_NO_CEILING, {}
            return
        assert state is not None
        if any(part.component.top_n == 1 and (part.component.price_winter or part.component.price_summer)
               for part in state.parts):
            self.acting, self.acting_reason, self.soft = False, SHADOW_TOP_ONE, {}
            return
        if self.priced_since is None or now - self.priced_since < timedelta(days=ACT_AFTER_DAYS):
            self.acting, self.acting_reason, self.soft = False, SHADOW_NEW_PRICE, {}
            return
        tracker = self.site.demand.tracker
        if own_days([*tracker.previous, *tracker.hours], tracker.tz) < ACT_AFTER_DAYS:
            self.acting, self.acting_reason, self.soft = False, SHADOW_LEARNING, {}
            return
        house = house_for_every_hour(
            self.site.house_forecast.plan_kw_by_hour(now), priced, [*tracker.previous, *tracker.hours], now,
            tracker.tz, _holidays([part.component for part in state.parts]),
        )
        self.soft = {start: ceiling.kw for start, ceiling in noadd_ceiling(priced, house).items()}
        self.acting, self.acting_reason = True, None

    def acts_from(self) -> datetime | None:
        """When don't add acts at the earliest by the priced-since rule (`ACT_AFTER_DAYS` after `priced_since`), `None`
        without a priced part."""
        return None if self.priced_since is None else self.priced_since + timedelta(days=ACT_AFTER_DAYS)

    def soft_level_kw(self, now: datetime) -> float | None:
        """The level the live hold keeps the running hour (or quarter) under for don't add (kW, before the hold's
        margin): S'_h, lifted to the running day's peak so far; `None` while don't add does not act or no priced part
        counts the running hour. Never raises."""
        try:
            if not self.acting or self.state is None:
                return None
            tz = self.site.demand.tracker.tz
            kw = self.soft.get(hour_start(now, tz))
            if kw is None:
                return None
            from ..battery.demand_plan import peak_so_far  # noqa: PLC0415 - it imports the battery plan

            peak = peak_so_far(self.state.parts, now, tz)
            return kw if peak is None else max(kw, peak)
        except Exception:  # noqa: BLE001 - no soft level: nothing held for it
            self._failed("soft_level", "no soft level")
            return None

    def _make(
        self,
        components: Sequence[DemandComponent],
        windows: Sequence[tuple[datetime, datetime, float]],
        charges: Sequence[Charge],
        now: datetime,
    ) -> CeilingState:
        site = self.site
        tracker = site.demand.tracker
        forecast = site.house_forecast
        low = _band_low(forecast, now)
        house = with_cars(p25_house(forecast.plan_kw_by_hour(now, heat=False), low), windows)
        return ceiling_state(
            components,
            tracker.month_hours(now),
            [*tracker.previous, *tracker.hours],
            house,
            now,
            tracker.tz,
            band=low is not None,
            charges=charges,
        )

    def _predicted_charges(self, now: datetime, tz: str) -> tuple[Charge, ...]:
        """The cars' charges predicted for the rest of the month, made again once per hour."""
        current = hour_start(now, tz)
        if self._charges is not None and self._charges[0] == current:
            return self._charges[1]
        try:
            history = past_charges(self.site, now)
        except Exception:  # noqa: BLE001 - no history read: no car day predicted
            _LOGGER.debug("SpotNav site demand ceiling: the cars' charges could not be read", exc_info=True)
            history = []
        found = tuple(predicted_charges(history, now, last_day_of_month(now, tz), tz))
        self._charges = (current, found)
        return found

    def car_inputs(self, charger_entry_id: str, now: datetime) -> CarCeiling | None:
        """What `charger_entry_id`'s plan under the ceiling is held under (see the module), `None` without a priced
        ceiling. Never raises."""
        try:
            return self._car_inputs(charger_entry_id, now)
        except Exception:  # noqa: BLE001 - a shadow figure never disturbs the plan
            self._failed("car_inputs", "no ceiling for the car's plan")
            return None

    def _car_inputs(self, charger_entry_id: str, now: datetime) -> CarCeiling | None:
        from ..battery.plan_shadow import car_kw_in  # noqa: PLC0415 - it imports the battery plan
        from ..pricing.price_source import site_demand_components  # noqa: PLC0415 - it imports the planner

        state = self.refresh(now)
        if state is None or not any(ceiling.price > 0 for ceiling in state.hours.values()):
            return None
        site = self.site
        tz = site.demand.tracker.tz
        others = _car_windows(site, exclude=charger_entry_id)
        if len(others) != len(_car_windows(site)):
            # The car's own installed plan is in the predicted peaks: made again without it, once per site ceiling and
            # other cars' plans.
            key = (self._key, tuple(others))
            kept = self._without.get(charger_entry_id)
            if kept is not None and kept[0] == key:
                state = kept[1]
            else:
                components = site_demand_components(site.hass, site.entry_id)
                state = self._make(components, others, state.charges, now)
                self._without[charger_entry_id] = (key, state)
        ceilings = {start: ceiling for start, ceiling in state.hours.items() if ceiling.price > 0}
        tracker = site.demand.tracker
        return CarCeiling(
            ceilings=ceilings,
            # Every hour of the car's window with a house figure, beyond the forecast too: an hour without one would
            # leave the car's room uncapped there.
            house_kw=house_for_every_hour(
                site.house_forecast.plan_kw_by_hour(now), ceilings, [*tracker.previous, *tracker.hours], now, tz,
                _holidays([part.component for part in state.parts]),
            ),
            others_kw={start: car_kw_in(start, start + HOUR, others) for start in state.hours},
            tz=tz,
        )

    def _log_day(self, now: datetime) -> None:
        """Once per local day: what the plans as made would cost against the ceiling, in the site's change log."""
        state = self.state
        if state is None or not state.hours:
            return
        tz = self.site.demand.tracker.tz
        today = now.astimezone(time_zones.require_zone(tz)).date()
        if self._logged_day == today:
            return
        self._logged_day = today
        self.last_cost = plan_cost(state.hours, planned_import(self.site, now), tz)
        self.site._log_target(  # noqa: SLF001 - the site's own debug log
            None,
            "demand_ceiling",
            days=[cost.as_dict() for cost in self.last_cost],
            parts=[
                {"threshold_kw": part["threshold_kw"], "marginal": part["marginal"]}
                for part in (_part_dict(part) for part in state.parts)
            ],
        )

    def as_dict(self) -> dict[str, Any]:
        """The diagnostics' and the house answer's `demand_ceiling`: `{state: "acting" | "shadow", reason,
        shadow_reason, ...the state, soft, plan_cost}`."""
        found: dict[str, Any] = {
            "state": "acting" if self.acting else "shadow",
            "reason": self.reason,
            "shadow_reason": self.acting_reason,
            "priced_since": None if self.priced_since is None else self.priced_since.isoformat(),
        }
        if self.state is not None:
            found.update(self.state.as_dict())
        if self.soft:
            found["soft"] = [[start.isoformat(), round(kw, 3)] for start, kw in sorted(self.soft.items())]
        found["plan_cost"] = [cost.as_dict() for cost in self.last_cost]
        return found


def _band_low(forecast: Any, now: datetime) -> Callable[[float, datetime], float] | None:
    """The house forecast's error band at `PREDICTED_QUANTILE` (its low figure), `None` while none is learnt."""
    from .forecast_band import FORM_ADDITIVE, HIGH_Q, learn, pairs_from_log  # noqa: PLC0415
    from .forecast_log import KIND_HOUSE_MEDIAN  # noqa: PLC0415

    band = learn(
        pairs_from_log(forecast.log.hours(KIND_HOUSE_MEDIAN)),
        now,
        forecast.log.tz,
        FORM_ADDITIVE,
        holidays=forecast.holidays,
        quantiles=(PREDICTED_QUANTILE, HIGH_Q),
    )
    if band is None:
        return None
    return lambda value, start: band.bounds(value, start)[0]


def _car_windows(site: Any, exclude: str | None = None) -> list[tuple[datetime, datetime, float]]:
    """The cars' installed plans as `(start, end, kW)` windows (all but `exclude`'s); none where they cannot be
    read."""
    from ..battery.plan_runtime import site_car_windows  # noqa: PLC0415 - it imports the site

    try:
        if exclude is None:
            return site_car_windows(site.hass, site)
        return site_car_windows(site.hass, site, exclude=exclude)
    except Exception:  # noqa: BLE001 - no car plan: none counted
        return []


def house_for_every_hour(
    by_hour: Mapping[datetime, float],
    starts: Iterable[datetime],
    history: Sequence[HourMean],
    now: datetime,
    tz: str,
    holidays: Iterable[date] = (),
) -> dict[datetime, float]:
    """The house per hour (`by_hour`, its forecast) with each hour of `starts` the forecast does not know filled with
    the house's median for that local hour and day type over its last days (`demand_cost.history_hour_profile`, every
    hour counted): the forecast ends within a day, a car's window and the ceiling's 48 hours run past it. An hour no
    history knows is left out."""
    missing = [start for start in starts if start not in by_hour]
    found = dict(by_hour)
    if not missing:
        return found
    profile = history_hour_profile(DemandComponent(), history, now, tz)
    zone = time_zones.require_zone(tz)
    days_off = tuple(holidays)
    for start in missing:
        local = start.astimezone(zone)
        kw = profile.get((day_kind(local.date(), days_off), local.hour))
        if kw is not None:
            found[start] = kw
    return found


def _holidays(components: Sequence[DemandComponent]) -> tuple[date, ...]:
    """The public holidays the parts' windows leave out (the day type of an hour beyond the forecast)."""
    return next((tuple(part.window.holidays) for part in components if part.window is not None), ())


def priced_keys(components: Sequence[DemandComponent]) -> tuple[str, ...]:
    """Each part with a price in some season, as the shape its peak is counted by (its price left out: a new price on
    a part already priced is no new part)."""
    found = {
        json.dumps({key: value for key, value in part.as_dict().items() if key != "price_per_kw"}, sort_keys=True,
                   default=str)
        for part in components
        if part.price_winter or part.price_summer
    }
    return tuple(sorted(found))


def own_days(hours: Iterable[HourMean], tz: str) -> int:
    """How many local days have a complete hour the site measured itself (not one read from the statistics)."""
    zone = time_zones.require_zone(tz)
    return len({hour.start.astimezone(zone).date() for hour in hours if not hour.imported and not hour.incomplete})


def last_day_of_month(now: datetime, tz: str) -> date:
    """The running month's last local day."""
    year, month = month_of(hour_start(now, tz), tz)
    return date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)


def session_max_kw(session: Any) -> float:
    """The most a stored charge drew over one of its price intervals (kW), else its mean over the charge."""
    best = 0.0
    for piece in getattr(session, "intervals", ()) or ():
        hours = (piece.end - piece.start).total_seconds() / 3600.0
        if hours > 0:
            best = max(best, piece.kwh / hours)
    if best <= 0 and session.end is not None:
        hours = (session.end - session.start).total_seconds() / 3600.0
        best = session.energy_kwh / hours if hours > 0 else 0.0
    return best


def past_charges(site: Any, now: datetime) -> list[Charge]:
    """The site's chargers' finished charges of the last `WEEKS` weeks as `car_days.Charge`s: plugged in (else
    started) to the charger's daily departure after it, else to the charge's end."""
    from ..const import CONF_CHARGER_ENTRY_IDS  # noqa: PLC0415
    from ..runtime import domain_data, preview_for  # noqa: PLC0415 - the charger side imports the site

    store = domain_data(site.hass).session_store
    if store is None:
        return []
    tz = site.demand.tracker.tz
    since = now - timedelta(days=7 * WEEKS + 2)
    found: list[Charge] = []
    for charger_entry_id in site.config.get(CONF_CHARGER_ENTRY_IDS) or []:
        preview = preview_for(site.hass, charger_entry_id)
        departure = None if preview is None else preview.daily_departure()
        for session in store.closed_raw(charger_entry_id):
            if session.end is None or session.end < since or session.energy_kwh <= 0:
                continue
            plugged, leaves = plugged_window(session.plugged_in_at or session.start, session.end, departure, tz)
            max_kw = session_max_kw(session)
            if max_kw > 0:
                found.append(Charge(plugged, leaves, session.energy_kwh, max_kw))
    return found


def planned_import(site: Any, now: datetime) -> Callable[[datetime], float | None]:
    """What the plans as made import in the hour starting at `start` (kW): the house forecast as the plans count on
    it, the cars' installed plans and the battery's planned grid charge; `None` for an hour the forecast does not
    know."""
    from ..battery.plan_shadow import car_kw_in  # noqa: PLC0415
    from ..heat.runtime import battery_charge_by_hour  # noqa: PLC0415

    house = site.house_forecast.plan_kw_by_hour(now)
    windows = _car_windows(site)
    plan = getattr(site.battery_shadow, "plan", None)
    battery = battery_charge_by_hour(getattr(plan, "plan", ()) or ())

    def at(start: datetime) -> float | None:
        kw = house.get(start)
        if kw is None:
            return None
        return kw + car_kw_in(start, start + HOUR, windows) + battery.get(start, 0.0)

    return at

