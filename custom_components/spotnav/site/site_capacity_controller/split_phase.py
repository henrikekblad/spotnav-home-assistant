"""A site whose legs read 100-135 V: a North American split-phase supply (120 V to neutral, 240 V between the legs),
which SpotNav does not model yet. It would take it for three phases: a meter's power turned into amps at 230 V (about
1.9 times too few amps on a 120 V leg) and every kW cap at √3 x 400 V (about 2.9 times too much). So while a leg reads
so, the site's measurement is unusable (`invalid_measurements`, `REASON_SPLIT_PHASE`): load balancing holds as for a
lost meter (the chargers stepped to their lowest current, a DC charger too), and the home battery and the other loads
are given nothing from the grid, so no kW cap is written. One Repairs issue says so while it holds and goes by itself
once no leg has read so for `SPLIT_RELEASE_S`.

The legs' voltages are those a derived site reads per phase (`CONF_DERIVED_ENTITIES`, `voltage`), fresh; a site that
reads none (a direct site, a derived one at the nominal voltage) is not judged here."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Mapping
from typing import Any, Final, TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from ...const import (
    CONF_DERIVED_ENTITIES,
    CONF_MAX_AGE_S,
    CONF_MEASUREMENT_MODE,
    DEFAULT_MAX_AGE_S,
    DOMAIN,
    MEASUREMENT_MODE_DERIVED,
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
#: How long no leg must read so before the hold ends (s): a reading that blinks does not hand the site back.
SPLIT_RELEASE_S: Final = 600.0


def split_phase_issue_id(entry_id: str) -> str:
    return f"{SPLIT_PHASE_SITE_ISSUE}_{entry_id}"


def reads_split_phase(volts: Mapping[str, float | None]) -> str | None:
    """The first leg whose voltage reads within `SPLIT_LEG_V`, or `None`."""
    low, high = SPLIT_LEG_V
    return next((phase for phase, value in volts.items() if value is not None and low <= value <= high), None)


@callback
def async_delete_split_phase_issue(hass: HomeAssistant, entry_id: str) -> None:
    with contextlib.suppress(Exception):  # the issue is words only: never in a decision's way
        ir.async_delete_issue(hass, DOMAIN, split_phase_issue_id(entry_id))


class SplitPhase(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def _leg_volts(self) -> dict[str, float | None]:
        if self.config.get(CONF_MEASUREMENT_MODE) != MEASUREMENT_MODE_DERIVED:
            return {}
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

    def _split_phase(self) -> bool:
        """Whether the site is held as split-phase (see the module): a leg reads 120 V now, or did within
        `SPLIT_RELEASE_S`."""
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
        return self._split_seen_at is not None

    def _sync_split_phase_issue(self) -> None:
        """The Repairs issue of `_split_phase`: raised once while it holds, deleted once it ends."""
        if self._closed:
            return
        held = self._split_seen_at is not None
        if held == self._split_issue_raised:
            return
        self._split_issue_raised = held
        if not held:
            async_delete_split_phase_issue(self.hass, self.entry_id)
            return
        site = self.hass.config_entries.async_get_entry(self.entry_id)
        entities: Mapping[str, Any] = self.config.get(CONF_DERIVED_ENTITIES) or {}
        with contextlib.suppress(Exception):  # the issue is words only: never in a decision's way
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                split_phase_issue_id(self.entry_id),
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=SPLIT_PHASE_SITE_ISSUE,
                translation_placeholders={
                    "site": self.entry_id if site is None else site.title,
                    "entity": str((entities.get(self._split_leg or "") or {}).get("voltage") or self._split_leg),
                },
            )
