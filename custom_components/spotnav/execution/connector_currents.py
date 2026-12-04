"""A detected charger on a charge point with several connectors whose stored current sensors are another connector's.

Detection took the first sensor with a current key on the device, whichever connector it belonged to, so a Charge
Amps HALO driven on its Type 2 connector could be stored reading the socket's currents: 0 A all through a charge. The
regulator then judges the charger's share of the site from a wrong 0 (cautious, it pauses more than it needs to, but
wrong). Detection now prefers the control's own connector (`charger_entities.EntityMatcher.scope`); this moves an
existing charger to it at setup, once, and only where:

* the charger was detected (`MODE_DETECTED`) and its profile names three current sensors;
* the charge control's unique id tells its connector (`charger_entities.unique_id_scope`);
* each stored sensor is on the device under another connector, and the control's own connector has all three.

The charger's entry and its site's measured-current source for it are rewritten together, the site's only where it
reads exactly the stored sensors (a source a person chose stays). Nothing else is touched.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState, UnknownEntry
from homeassistant.core import callback, HomeAssistant
from homeassistant.helpers import entity_registry as er

from ..const import (
    CONF_CHARGE_CONTROL,
    CONF_CHARGER_CURRENT_ENTITIES,
    CONF_CHARGER_PLATFORM,
    CONF_MEASURED_CURRENT_SOURCE,
    CONF_MODE,
    CONF_PHASE_WIRING,
    MODE_DETECTED,
)
from ..planning.first_run import site_for_charger
from .charger_entities import control_scope, EntityMatcher, is_current_sensor
from .charger_profiles import profile_for

_LOGGER = logging.getLogger(__name__)

_PHASES = 3


def own_connector_currents(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, str] | None:
    """`{stored sensor: the control's own connector's sensor}` for a detected charger whose stored current sensors are
    all another connector's (see the module), or `None` when nothing is to change."""
    if data.get(CONF_MODE) != MODE_DETECTED:
        return None
    stored = data.get(CONF_CHARGER_CURRENT_ENTITIES)
    if not isinstance(stored, list) or len(stored) != _PHASES or not all(isinstance(e, str) for e in stored):
        return None
    profile = profile_for(data.get(CONF_CHARGER_PLATFORM))
    if profile is None or len(profile.current_sensor_keys) != _PHASES:
        return None
    charge_control = data.get(CONF_CHARGE_CONTROL)
    if not isinstance(charge_control, str):
        return None
    scope = control_scope(hass, charge_control, profile)
    if not scope:
        return None
    registry = er.async_get(hass)
    control = registry.async_get(charge_control)
    if control is None or control.device_id is None:
        return None
    stored_entries = [registry.async_get(entity_id) for entity_id in stored]
    if any(
        entry is None
        or entry.device_id != control.device_id
        or entry.platform != profile.platform
        or (entry.unique_id or "").lower().startswith(scope)
        for entry in stored_entries
    ):
        # A sensor gone, of another device or integration (a person's choice), or already the control's own.
        return None
    entries = [
        entry
        for entry in er.async_entries_for_device(registry, control.device_id, include_disabled_entities=True)
        if entry.platform == profile.platform
    ]
    matcher = EntityMatcher(hass, entries, profile, scope=scope)
    own: list[str] = []
    for key in profile.current_sensor_keys:
        found = matcher.first("sensor", (key,))
        if found is None or not (found.unique_id or "").lower().startswith(scope) or not is_current_sensor(hass, found):
            return None
        if found.disabled_by is not None:
            # Moving to a disabled sensor would read nothing; the stored ones stay until the person enables it.
            _LOGGER.debug("%s: the control's own %s is disabled; the current sensors are not moved", charge_control, found.entity_id)
            return None
        own.append(found.entity_id)
    if len(set(own)) != _PHASES:
        return None
    return dict(zip(stored, own))


def _site_source_moved(source: Any, moved: dict[str, str]) -> dict[str, Any] | None:
    """The site's stored measured-current source with each moved sensor replaced, or `None` when it does not read
    exactly the stored sensors (a source a person chose, or another kind)."""
    if not isinstance(source, dict) or source.get("kind") != "separate_entities":
        return None
    entity_ids = source.get("entity_ids")
    if not isinstance(entity_ids, dict) or not entity_ids:
        return None
    if not all(isinstance(value, str) and value in moved for value in entity_ids.values()):
        return None
    return {**source, "entity_ids": {phase: moved[value] for phase, value in entity_ids.items()}}


#: The site states whose running or starting setup may hold the data from before a move.
_RUNNING_OR_STARTING = frozenset({ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS})


async def _async_reload_site(hass: HomeAssistant, entry_id: str) -> None:
    """Reload the site after a move; a site deleted meanwhile (before the task runs or while the reload waits for its
    setup) has nothing to reload."""
    if hass.config_entries.async_get_entry(entry_id) is None:
        return
    try:
        await hass.config_entries.async_reload(entry_id)
    except UnknownEntry:
        _LOGGER.debug("The site %s was removed before its reload", entry_id)


@callback
def async_move_to_own_connector(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """At a charger's setup, before its controller reads the config: move stored current sensors that are another
    connector's to the control's own (see the module). Returns whether anything moved."""
    moved = own_connector_currents(hass, dict(entry.data))
    if moved is None:
        return False
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_CHARGER_CURRENT_ENTITIES: list(moved.values())}
    )
    site = site_for_charger(hass, entry.entry_id)
    if site is not None:
        wiring_all = site.data.get(CONF_PHASE_WIRING)
        wiring = wiring_all.get(entry.entry_id) if isinstance(wiring_all, dict) else None
        if isinstance(wiring_all, dict) and isinstance(wiring, dict):
            source = _site_source_moved(wiring.get(CONF_MEASURED_CURRENT_SOURCE), moved)
            if source is not None:
                hass.config_entries.async_update_entry(
                    site,
                    data={
                        **site.data,
                        CONF_PHASE_WIRING: {
                            **wiring_all,
                            entry.entry_id: {**wiring, CONF_MEASURED_CURRENT_SOURCE: source},
                        },
                    },
                )
                if site.state in _RUNNING_OR_STARTING:
                    # A running site copied its data when it was built, and one still setting up (a charger's
                    # setup at HA start) may have copied it already: reload it so it reads the moved sensors. HA's
                    # reload waits for a setup in progress to finish first. A site not loaded yet, or waiting to
                    # retry, reads the moved data when it sets up.
                    hass.async_create_task(_async_reload_site(hass, site.entry_id), f"reload site {site.entry_id}")
    _LOGGER.info(
        "%s: the current sensors %s are another connector's; reading the charger's own %s instead",
        entry.title,
        ", ".join(moved),
        ", ".join(moved.values()),
    )
    return True
