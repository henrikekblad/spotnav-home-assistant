"""The house beside the chargers: the hour tracker fed each recompute (with the house forecast, the sun review and the
demand ceiling), the statistics' back-fill, the clock the hours are on, the heat settings the forecast reads, the
minute rows and the phase peaks sampled."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any, TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from ...const import CONF_HEAT, CONF_METER_BELONGS, CONF_HEAT_METER_ENTITY
from ...heat.config import read_config as read_heat_config
from ..house_loads import BELONG_HEAT, stored_belongs
from ...core.electric import site_fuse_kw
from .const import _DEMAND_ZONE_TTL_S
from .helpers import _home_zone, _phase_count

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class House(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    @callback
    def _async_sample_history(self, _now: datetime) -> None:
        self._history.sample(self)
        self.decision_history.sample(self)

    @callback
    def _async_sample_phase_peaks(self, _now: datetime) -> None:
        self.phase_peaks.sample(self, dt_util.utcnow().timestamp())

    @property
    def history_samples(self) -> dict[str, Any]:
        """The last 24 hours' minute rows, the site's and each member charger's (`site/site_history.py`)."""
        return self._history.samples

    def _observe_demand(self) -> None:
        """Give the hour tracker this recompute's net grid power and the chargers' draw (at most every few seconds).
        A measurement only: it never raises into the recompute and nothing here decides anything (the import target
        reads the hour it keeps, `_hold_to_import_target`, and says it holds nothing while the feed fails,
        `hour_feed_stalled`). Each part is kept apart, so one that fails never stops the others."""
        if not self.demand.due():
            return
        self._hour_feed_part("hour", self._feed_hour)
        self._hour_feed_part("house_forecast", self.house_forecast.tick)
        self._hour_feed_part("sun_review", self.sun_review.tick)
        self._hour_feed_part("demand_ceiling", lambda: self.demand_ceiling.refresh(self.demand.now()))
        if self.demand.backfill_due():
            self.async_start_backfill()

    def _feed_hour(self) -> None:
        """This recompute's readings to the hour tracker (`SiteDemand.observe`)."""
        from ...execution.solar_execution import site_car_w, site_net_grid_w  # noqa: PLC0415 - it imports us
        from ...pricing.price_source import site_demand_components, site_power_level  # noqa: PLC0415 - it imports the planner

        grid_w = site_net_grid_w(self)
        car_w = None if grid_w is None else site_car_w(self.hass, self, idle_unread_as_zero=True)
        # A battery's discharge is kept beside the hour for an import target under `battery_first` only; its
        # signed power on every site that reads one, for the house's whole load (`site/house_forecast.py`), and
        # 0 on a site without one (`grid - car` is then the house less the sun).
        discharge_w = self._battery_first_discharge()[1]
        battery_set, battery_w = self._battery_live_w()
        if battery_w is not None:
            # On the AC side, the meter's: a battery read at the battery (DC) leaves the inverter's loss out of
            # the house (`battery/conversion_loss.py`).
            battery_w = self._battery_ac_w(battery_w, grid_w)
        self.demand.observe(
            grid_w,
            car_w,
            self.demand_zone(),
            discharge_w,
            target=self._target_mark(),
            components=lambda: site_demand_components(self.hass, self.entry_id),
            outdoor_c=self.house_forecast.outdoor_c(),
            battery_w=battery_w if battery_set else 0.0,
            power_level=lambda: site_power_level(self.hass, self.entry_id),
        )

    def _hour_feed_part(self, part: str, run: Callable[[], object]) -> None:
        """Run one part of the hour's measurement. A failure is told once at WARNING, with its traceback, and counted;
        while it lasts the same failure is logged at DEBUG only; the first run that works again says so and clears it.
        Broad on purpose: the parts read other integrations' entities and the price sources, and a measurement must
        never disturb the site."""
        try:
            run()
        except Exception:  # noqa: BLE001 - a measurement must never disturb the site; told once, then counted
            failures = self._hour_feed_failures.get(part, 0) + 1
            self._hour_feed_failures[part] = failures
            if failures == 1:
                _LOGGER.warning(
                    "SpotNav site %s: the hour's import could not be measured (%s); told again once it works",
                    self.entry_id,
                    part,
                    exc_info=True,
                )
            else:
                _LOGGER.debug(
                    "SpotNav site %s: the hour's import still cannot be measured (%s, %d in a row)",
                    self.entry_id,
                    part,
                    failures,
                    exc_info=True,
                )
            return
        failures = self._hour_feed_failures.pop(part, None)
        if failures is not None:
            _LOGGER.info(
                "SpotNav site %s: the hour's import is measured again (%s, after %d failures)",
                self.entry_id,
                part,
                failures,
            )

    @property
    def hour_feed_stalled(self) -> bool:
        """Whether the hour tracker has not been fed since its feed began to fail (`_observe_demand`)."""
        return "hour" in self._hour_feed_failures

    @callback
    def async_start_backfill(self) -> bool:
        """Read the hours before SpotNav measured from Home Assistant's statistics, once, in the background
        (`SiteDemand.async_backfill`): only when the recorder runs. Whether it started. Changes nothing a charger is
        told now: an imported hour is shown and counted in the month's peaks, and in the import target's lift only
        when it is a running month's hour shown complete by the 5-minute statistics."""
        from homeassistant.core import CoreState  # noqa: PLC0415 - kept beside its only use

        from ..hour_statistics import recorder_ready, RecorderReader, site_series  # noqa: PLC0415

        if self._closed or self.hass.state is not CoreState.running or not recorder_ready(self.hass):
            return False
        from ...pricing.price_source import site_demand_components  # noqa: PLC0415 - it imports the planner

        try:
            series = site_series(self.hass, self.config)
            components = site_demand_components(self.hass, self.entry_id)
        except Exception:  # noqa: BLE001 - a back-fill must never disturb the site
            _LOGGER.debug("SpotNav site %s: the statistics' sources could not be read", self.entry_id, exc_info=True)
            return False
        # Marked as running at once, so the next recompute does not start another.
        self.demand._backfill_running = True  # noqa: SLF001 - the demand's own flag, set before the task runs

        async def run() -> None:
            self.demand._backfill_running = False  # noqa: SLF001 - async_backfill sets it again
            await self.demand.async_backfill(RecorderReader(self.hass), series, components)

        self._backfill_task = self.hass.async_create_background_task(run(), f"spotnav_site_backfill_{self.entry_id}")
        return True

    def demand_zone(self) -> str:
        """The clock the site's hours and months are on: its electricity price's area's, else Home Assistant's."""
        now = time.monotonic()
        if self._demand_zone is not None and now - self._demand_zone[0] < _DEMAND_ZONE_TTL_S:
            return self._demand_zone[1]
        zone = _home_zone(self.hass)
        try:
            from ...pricing.price_source import site_price_source  # noqa: PLC0415 - it imports the planner

            source = site_price_source(self.hass, self.entry_id)
            if source is not None and source.area is not None and source.area.tz:
                zone = source.area.tz
        except Exception:  # noqa: BLE001 - Home Assistant's own zone is the fallback
            _LOGGER.debug("SpotNav site %s: no price area for the hour's clock", self.entry_id, exc_info=True)
        self._demand_zone = (now, zone)
        return zone

    def _heat_zones(self) -> tuple[str, ...]:
        """The climates chosen as zones in the heat settings (`heat/config.py`), read from the entry: they are written
        without a reload."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        raw = None if entry is None else entry.data.get(CONF_HEAT)
        return tuple(zone.entity_id for zone in read_heat_config(raw).zones)

    def _heat_outdoor_sensor(self) -> str | None:
        """The outdoor sensor chosen in the heat settings (`heat/config.py`; `None`: the house forecast's own), read
        from the entry: it is written without a reload."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        raw = None if entry is None else entry.data.get(CONF_HEAT)
        return read_heat_config(raw).outdoor_sensor

    def _heat_moved_meters(self) -> tuple[str, ...]:
        """The Energy dashboard devices the household moved to heat in the house pie (`CONF_METER_BELONGS`)."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        belongs = stored_belongs(None if entry is None else entry.data, CONF_METER_BELONGS)
        return tuple(stat for stat, value in belongs.items() if value == BELONG_HEAT)

    def _main_fuse_kw(self) -> float | None:
        """The main fuse's capacity (kW, three phases on the site's network or the one phase of a single-phase site,
        `site_fuse_kw`); `None` where it is not set, 0 kW where it is stored but unusable."""
        return site_fuse_kw(self.config, _phase_count(self))

    def _heat_meter_setting(self) -> str | None:
        """The heat pump meter chosen in the site settings (`None`: found by itself or none), read from the entry: it
        is written without a reload."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        value = (self.config if entry is None else entry.data).get(CONF_HEAT_METER_ENTITY)
        return value if isinstance(value, str) and value else None
