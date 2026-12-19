"""A site whose fuse is read from an inverter's own phase sensors (`site/inverter_meter.py`), saved before the flows
refused them: those sensors never see the house's loads or a charger fed straight from the grid, so load balancing
on them is blind. While any is set, the site's measurement is unusable (`invalid_measurements`,
`REASON_INVERTER_METER`): load balancing holds as for a lost meter (the chargers stepped to their lowest current) and
the home battery and other loads are given nothing from the grid. One Repairs issue names the sensors and, where
detection finds them, the grid meter's of the same integration; it goes by itself once the site's meter is set right
(the settings saved reload the site), or with the site.

Judged from the entity registry only, never from a reading: a pick that is wrong is wrong whatever it reads."""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from ...const import CONF_DERIVED_ENTITIES, CONF_DIRECT_ENTITIES, DOMAIN, INVERTER_METER_SITE_ISSUE
from ..inverter_meter import FUSE_DERIVED_ROLES, fuse_meter_entities, grid_meter_suggestion, inverter_entity_ids
from ..site_capacity import PHASES

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs

#: The issue's text where the grid meter's sensors are found (the same issue id).
INVERTER_METER_FOUND_KEY = f"{INVERTER_METER_SITE_ISSUE}_found"


def inverter_meter_issue_id(entry_id: str) -> str:
    return f"{INVERTER_METER_SITE_ISSUE}_{entry_id}"


@callback
def async_delete_inverter_meter_issue(hass: HomeAssistant, entry_id: str) -> None:
    with contextlib.suppress(Exception):  # the issue is words only: never in a decision's way
        ir.async_delete_issue(hass, DOMAIN, inverter_meter_issue_id(entry_id))


class InverterMeter(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def _inverter_meter(self) -> tuple[str, ...]:
        """The inverter's own sensors the site's fuse is read from (see the module); empty on a site measured right.
        Read from the registry each time (a few lookups): an integration that sets up after SpotNav, or an entity
        renamed, is seen at the next calculation."""
        return inverter_entity_ids(self.hass, fuse_meter_entities(self.config))

    def _sync_inverter_meter_issue(self) -> None:
        """The Repairs issue of `_inverter_meter`: raised once while it holds, deleted once it ends."""
        if self._closed:
            return
        found = self._inverter_meter()
        if found == self._inverter_meter_raised:
            return
        self._inverter_meter_raised = found
        if not found:
            async_delete_inverter_meter_issue(self.hass, self.entry_id)
            return
        _LOGGER.warning(
            "SpotNav site %s: the main fuse is read from the inverter's own sensors (%s), not the grid meter: load "
            "balancing is held and nothing is taken from the grid for the battery or other loads until the site's "
            "meter is set to the grid meter",
            self.entry_id,
            ", ".join(found),
        )
        site = self.hass.config_entries.async_get_entry(self.entry_id)
        placeholders = {"site": self.entry_id if site is None else site.title, "entities": ", ".join(found)}
        grid = self._grid_meter_suggestions(found)
        if grid:
            placeholders["grid"] = ", ".join(grid)
        with contextlib.suppress(Exception):  # the issue is words only: never in a decision's way
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                inverter_meter_issue_id(self.entry_id),
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=INVERTER_METER_FOUND_KEY if grid else INVERTER_METER_SITE_ISSUE,
                translation_placeholders=placeholders,
            )

    def _grid_meter_suggestions(self, found: tuple[str, ...]) -> tuple[str, ...]:
        """The grid meter's sensors of the same integration that stand in each refused one's place and phase."""
        suggestions: list[str] = []
        direct = self.config.get(CONF_DIRECT_ENTITIES) or {}
        derived = self.config.get(CONF_DERIVED_ENTITIES) or {}
        for phase in PHASES:
            places = [("current", direct.get(phase))]
            places += [(role, (derived.get(phase) or {}).get(role)) for role in FUSE_DERIVED_ROLES]
            for role, entity_id in places:
                if entity_id in found:
                    suggestion = grid_meter_suggestion(self.hass, entity_id, phase, role)
                    if suggestion is not None:
                        suggestions.append(suggestion)
        return tuple(dict.fromkeys(suggestions))
