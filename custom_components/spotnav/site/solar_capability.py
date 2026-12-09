"""Whether a site can run solar and hybrid, and if not, the one stable reason.

Solar needs the grid's signed power. A derived site has it per phase. A direct site (per-phase current
only, no direction) has it only when the meter's total grid power is configured
(`CONF_GRID_POWER_SOURCE`). Pure Python, shared by the strategy picker, the dashboard, the capability
snapshot and the solar executor so they cannot disagree.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from ..const import (
    CONF_BATTERY_AGGREGATE_POWER_ENTITY,
    CONF_BATTERY_PER_PHASE_SOURCE,
    CONF_GRID_POWER_SOURCE,
    CONF_MEASUREMENT_MODE,
    MEASUREMENT_MODE_DERIVED,
    MEASUREMENT_MODE_DIRECT,
)
from .measurement_source import grid_power_source_from_dict

#: A direct site without the meter's total grid power.
REASON_NEEDS_TOTAL_GRID_POWER: Final = "needs_total_grid_power"
#: No usable measurement at all (a site not configured, or a charger with no site).
REASON_NEEDS_SURPLUS_MEASUREMENT: Final = "needs_solar_surplus_measurement"


@dataclass(frozen=True, slots=True)
class SolarCapability:
    """`capable`, and the stable `reason` it is not (`None` when it is)."""

    capable: bool
    reason: str | None = None


def solar_capability(measurement_mode: Any, grid_power_source: Any) -> SolarCapability:
    """The capability of a site in `measurement_mode` whose stored total is `grid_power_source`."""
    if measurement_mode == MEASUREMENT_MODE_DERIVED:
        return SolarCapability(True)
    if measurement_mode == MEASUREMENT_MODE_DIRECT:
        if grid_power_source_from_dict(grid_power_source) is not None:
            return SolarCapability(True)
        return SolarCapability(False, REASON_NEEDS_TOTAL_GRID_POWER)
    return SolarCapability(False, REASON_NEEDS_SURPLUS_MEASUREMENT)


def site_solar_capable(config: Mapping[str, Any]) -> bool:
    """Whether the site with this configuration can run solar and hybrid."""
    return solar_capability(config.get(CONF_MEASUREMENT_MODE), config.get(CONF_GRID_POWER_SOURCE)).capable


def home_battery_configured(config: Mapping[str, Any]) -> bool:
    """Whether the site's configuration names a home battery's power, as a whole or per phase."""
    return bool(config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY) or config.get(CONF_BATTERY_PER_PHASE_SOURCE))
