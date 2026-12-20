"""A site whose legs read 100-135 V: a North American split-phase supply (120 V to neutral, 240 V between the legs),
which SpotNav does not model yet. It would take it for three phases: a meter's power turned into amps at 230 V (about
1.9 times too few amps on a 120 V leg) and every kW cap at √3 x 400 V (about 2.9 times too much). So while a leg reads
so, the site's measurement is unusable (`invalid_measurements`, `REASON_SPLIT_PHASE`): load balancing holds as for a
lost meter (the chargers stepped to their lowest current, a DC charger too), and the home battery and the other loads
are given nothing from the grid, so no kW cap is written. One Repairs issue says so while it holds and goes by itself
once no leg has read so for `SPLIT_RELEASE_S`.

Two hints, either holds:

* **The legs' voltages** a derived site reads per phase (`CONF_DERIVED_ENTITIES`, `voltage`), fresh: one within
  `SPLIT_LEG_V` while no other reads `SPLIT_OTHER_LEG_V` or more (a split-phase supply reads about 120/120 V and no
  third leg; 230/230/115 V is a lost phase or a meter's fault). Never on a site set to 230 V between phases or in a
  country of `grid_voltage.IT_NETWORK_COUNTRIES`: an IT network reads about 133 V from each phase to earth.
* **Home Assistant's country** (`hass.config.country`) in `SPLIT_PHASE_COUNTRIES`: homes there are on 100-127 V to
  neutral, so a direct site or a derived one at the nominal voltage, which read no voltage, are held too; only a site
  that balances loads (a direct or derived measurement and a main fuse set): elsewhere no hold and no issue. A reading of
  200-250 V on every leg does not lift it: a split-phase pair reads 240 V between its legs, which a meter may report
  per leg. The hold by country ends at once when the country changes (no reading to wait out); one by a reading ends
  `SPLIT_RELEASE_S` after the last one. A country not set changes nothing."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Mapping
from typing import Any, Final, TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from ...core.electric import stored_voltage_between_phases_v
from ...planning.grid_voltage import IT_NETWORK_COUNTRIES
from ...const import (
    CONF_DERIVED_ENTITIES,
    CONF_MAIN_FUSE_A,
    CONF_MAX_AGE_S,
    CONF_MEASUREMENT_MODE,
    DEFAULT_MAX_AGE_S,
    DOMAIN,
    MEASUREMENT_MODE_DERIVED,
    MEASUREMENT_MODE_DIRECT,
    SPLIT_PHASE_SITE_ISSUE,
)
from ..site_capacity import PHASES
from .decide.phases import supply_reading

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs

#: A leg reading within this band (V) is a split-phase leg's 120 V, never a 230 V phase's.
SPLIT_LEG_V: Final = (100.0, 135.0)
#: A leg at or above this (V) beside a 120 V one is a 230 V phase: the 120 V one is no split-phase leg.
SPLIT_OTHER_LEG_V: Final = 200.0
#: The voltage between phases (V) of an IT network: its legs read about 133 V to earth, never split-phase.
IT_VOLTS_BETWEEN_PHASES: Final = 230.0
#: Countries whose homes are on 100-127 V to neutral (Home Assistant's ISO 3166 codes): US, Puerto Rico, Canada and
#: Mexico (120/240 V split-phase, the design's `plans/north_america_design.md`), Japan (100/200 V single-phase
#: three-wire) and Taiwan (110/220 V). Countries with mixed 120 V and 220 V homes are left out.
SPLIT_PHASE_COUNTRIES: Final = frozenset({"US", "PR", "CA", "MX", "JP", "TW"})
#: How long no leg must read so before the hold ends (s): a reading that blinks does not hand the site back.
SPLIT_RELEASE_S: Final = 600.0
#: The issue's text where Home Assistant's country holds the site (the same issue id).
SPLIT_PHASE_COUNTRY_KEY: Final = f"{SPLIT_PHASE_SITE_ISSUE}_country"


def split_phase_country(country: Any) -> str | None:
    """Home Assistant's country when it is in `SPLIT_PHASE_COUNTRIES`, else `None`."""
    code = country.strip().upper() if isinstance(country, str) else None
    return code if code in SPLIT_PHASE_COUNTRIES else None


def split_phase_issue_id(entry_id: str) -> str:
    return f"{SPLIT_PHASE_SITE_ISSUE}_{entry_id}"


def reads_split_phase(volts: Mapping[str, float | None]) -> str | None:
    """The first leg whose voltage reads within `SPLIT_LEG_V` while no leg reads `SPLIT_OTHER_LEG_V` or more, or
    `None`."""
    low, high = SPLIT_LEG_V
    if any(value is not None and value >= SPLIT_OTHER_LEG_V for value in volts.values()):
        return None
    return next((phase for phase, value in volts.items() if value is not None and low <= value <= high), None)


@callback
def async_delete_split_phase_issue(hass: HomeAssistant, entry_id: str) -> None:
    with contextlib.suppress(Exception):  # the issue is words only: never in a decision's way
        ir.async_delete_issue(hass, DOMAIN, split_phase_issue_id(entry_id))


class SplitPhase(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def _leg_volts(self) -> dict[str, float | None]:
        """The legs' fresh voltages where they can mean split-phase: none on a site set to 230 V between phases or
        in an IT network country (see the module)."""
        if self.config.get(CONF_MEASUREMENT_MODE) != MEASUREMENT_MODE_DERIVED:
            return {}
        country = self.hass.config.country
        if stored_voltage_between_phases_v(self.config) == IT_VOLTS_BETWEEN_PHASES or (
            isinstance(country, str) and country.strip().upper() in IT_NETWORK_COUNTRIES
        ):
            return {}
        return self._derived_supply_volts()

    def _derived_supply_volts(self) -> dict[str, float | None]:
        """A derived site's fresh voltage per phase that has a voltage entity, taken as it reads (0 V included, which
        the site's own voltage check refuses: `decide.phases.supply_reading`); `None` where unusable or old."""
        entities: Mapping[str, Any] = self.config.get(CONF_DERIVED_ENTITIES) or {}
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        volts: dict[str, float | None] = {}
        now = dt_util.utcnow()
        for phase in PHASES:
            entity_id = (entities.get(phase) or {}).get("voltage")
            state = self._state_or_none(entity_id) if isinstance(entity_id, str) and entity_id else None
            if state is None:
                continue
            age_s = (now - state.last_updated).total_seconds()
            if (reported := getattr(state, "last_reported", None)) is not None:
                age_s = min(age_s, (now - reported).total_seconds())
            unit = state.attributes.get("unit_of_measurement")
            volts[phase] = supply_reading(state.state, unit, "voltage", age_s=age_s, max_age_s=max_age_s)
        return volts

    def _load_balances(self) -> bool:
        """Whether the site balances loads under a fuse: a direct or derived measurement and a main fuse set. Only
        such a site is held by its country (a site without either has nothing to hold, and no issue)."""
        fuse = self.config.get(CONF_MAIN_FUSE_A)
        return self.config.get(CONF_MEASUREMENT_MODE) in (MEASUREMENT_MODE_DIRECT, MEASUREMENT_MODE_DERIVED) and (
            isinstance(fuse, (int, float)) and not isinstance(fuse, bool) and fuse > 0
        )

    def _split_phase(self) -> bool:
        """Whether the site is held as split-phase (see the module): Home Assistant's country says so on a site that
        balances loads (`_load_balances`), or a leg reads 120 V now or did within `SPLIT_RELEASE_S`."""
        country = split_phase_country(self.hass.config.country) if self._load_balances() else None
        if country != self._split_country:
            if country is not None:
                _LOGGER.warning(
                    "SpotNav site %s: Home Assistant's country is %s, whose homes are on 100-127 V, which SpotNav "
                    "does not support yet: load balancing is held and nothing is taken from the grid for the battery "
                    "or other loads",
                    self.entry_id,
                    country,
                )
            self._split_country = country
        leg = reads_split_phase(self._leg_volts())
        now = self._yield_now()
        if leg is not None:
            if self._split_seen_at is None:
                _LOGGER.warning(
                    "SpotNav site %s: %s reads a 120 V leg (split-phase), which SpotNav does not support yet: load "
                    "balancing is held and nothing is taken from the grid for the battery or other loads",
                    self.entry_id,
                    leg,
                )
            self._split_seen_at, self._split_leg = now, leg
        elif self._split_seen_at is not None and now - self._split_seen_at >= SPLIT_RELEASE_S:
            _LOGGER.info("SpotNav site %s: no leg has read 120 V for %d s; load balancing runs again", self.entry_id, SPLIT_RELEASE_S)
            self._split_seen_at = self._split_leg = None
        return self._split_seen_at is not None or self._split_country is not None

    def _sync_split_phase_issue(self) -> None:
        """The Repairs issue of `_split_phase`: raised once while it holds, deleted once it ends."""
        if self._closed:
            return
        # What the issue says: the reading where one is seen, else the country; `False`: no issue.
        said: str | bool = (
            "voltage" if self._split_seen_at is not None else f"country {self._split_country}" if self._split_country else False
        )
        if said == self._split_issue_raised:
            return
        self._split_issue_raised = said
        if said is False:
            async_delete_split_phase_issue(self.hass, self.entry_id)
            return
        site = self.hass.config_entries.async_get_entry(self.entry_id)
        name = self.entry_id if site is None else site.title
        if said == "voltage":
            entities: Mapping[str, Any] = self.config.get(CONF_DERIVED_ENTITIES) or {}
            key = SPLIT_PHASE_SITE_ISSUE
            placeholders = {
                "site": name,
                "entity": str((entities.get(self._split_leg or "") or {}).get("voltage") or self._split_leg),
            }
        else:
            key, placeholders = SPLIT_PHASE_COUNTRY_KEY, {"site": name, "country": str(self._split_country)}
        with contextlib.suppress(Exception):  # the issue is words only: never in a decision's way
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                split_phase_issue_id(self.entry_id),
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=key,
                translation_placeholders=placeholders,
            )
