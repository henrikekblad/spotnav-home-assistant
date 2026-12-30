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

A second repair below (`async_repair_charger_entities`) stops reading a stored measured current that is a setting or
not the charger's own (a Zaptec installation's available current), and fills in a missing status sensor; what it cannot
be certain of becomes a Repairs issue for the person.
"""

from __future__ import annotations

import logging
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry, ConfigEntryState, UnknownEntry
from homeassistant.core import callback, HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from ..const import (
    CONF_CHARGE_CONTROL,
    CONF_CHARGER_CURRENT_ENTITIES,
    CONF_CHARGER_PLATFORM,
    CONF_CHARGING_STATE,
    CONF_CURRENT_LIMIT,
    CONF_ENERGY_REGISTER_ENTITY,
    CONF_MEASURED_CURRENT_SOURCE,
    CONF_MODE,
    CONF_PHASE_WIRING,
    CONF_POWER_ENTITY,
    DOMAIN,
    MODE_DETECTED,
)
from ..planning.first_run import site_for_charger
from .charger_entities import (
    control_scope,
    EntityMatcher,
    is_current_sensor,
    is_setting_sensor,
    unique_id_scope,
)
from .charger_profiles import entity_matches_keys, PlatformProfile, profile_for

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
        found = matcher.first_reading(key)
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


# -- A charger's stored entities that are no reading of its own, and a missing status sensor ------------------------
#
# A Zaptec charger detected before the installation was told apart could be stored on the Installation device above
# it: the installation's available current per phase (a constant setting, 16 A) as the charger's measured current, and
# no status sensor. A setting read as a measured current says a draw that is not there, and the regulator then skips
# the room check of a start: a start without room under the fuse. At a charger's setup (`async_repair_charger_entities`):
#
# * a stored measured current that is no reading (`_no_reading`: a limit or a setting, an entity of the Installation
#   device above the charger, one of SpotNav's own) is replaced by the charger's own sensors only where exactly one of
#   each, enabled, is on the charge control's own device; otherwise it is no longer read at all (the charger's entry
#   and its site's source for it), so it never counts as a measured current, and where the charger's own device has
#   sensors the person could choose, a Repairs issue says so (`dropped_current_issue_wanted`);
# * a detected charger stored without a status sensor, of an integration whose other devices are no chargers (Zaptec,
#   Sigenergy: `_status_missing`), gets the one status sensor of its own device, where there is
#   exactly one and it is enabled; where that one is disabled, a Repairs issue asks for it to be enabled
#   (`status_to_enable`). Several are left alone: which one is the charger's is not certain.
#
# The other issues are views of the stored entries only (`charger_entity_issues`): a charger whose charge control is on
# a device that is no charger (`wrong_device`), and a charger that uses one of SpotNav's own entities (`own_entities`).

#: The charger entry's record of measured currents SpotNav stopped reading (`async_repair_charger_entities`), kept while
#: the person can choose the charger's own sensors and has not.
CONF_DROPPED_CURRENT_ENTITIES = "dropped_current_entities"


def _profile_of(data: dict[str, Any]) -> PlatformProfile | None:
    return profile_for(data.get(CONF_CHARGER_PLATFORM))


def _control_entry(hass: HomeAssistant, data: dict[str, Any]) -> er.RegistryEntry | None:
    charge_control = data.get(CONF_CHARGE_CONTROL)
    if not isinstance(charge_control, str) or not charge_control:
        return None
    return er.async_get(hass).async_get(charge_control)


def _parent_device_id(hass: HomeAssistant, device_id: str | None) -> str | None:
    device = dr.async_get(hass).async_get(device_id) if device_id else None
    via = getattr(device, "via_device_id", None)
    return via if isinstance(via, str) else None


def _no_reading(hass: HomeAssistant, data: dict[str, Any], entity_id: Any) -> bool:
    """Whether a stored measured-current entity is no reading of the charger's: one of SpotNav's own, or of the
    charger's own integration a limit or a setting (`is_setting_sensor`) or, for an integration whose other devices are
    no chargers (`PlatformProfile.device_keys`), an entity of the device above the charge control's (Zaptec's
    Installation). An entity the registry does not know, or of another integration (a person's
    clamp), is left alone."""
    if not isinstance(entity_id, str):
        return False
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return False
    if entry.platform == DOMAIN:
        return True
    profile = _profile_of(data)
    if profile is None or entry.platform != profile.platform:
        return False
    if any(is_setting_sensor(entry, key) for key in profile.current_sensor_keys):
        return True
    if not profile.device_keys:
        # A charge point's own device above its connectors (OCPP) holds its real meter: only an integration whose
        # other devices are no chargers (Zaptec's Installation, a Sigenergy plant) has a device above that is none.
        return False
    control = _control_entry(hass, data)
    parent = None if control is None else _parent_device_id(hass, control.device_id)
    return parent is not None and entry.device_id == parent


def _own_device_entries(hass: HomeAssistant, data: dict[str, Any]) -> tuple[list[er.RegistryEntry], str | None] | None:
    """The entries of the charge control's own device in the charger's integration and the control's scope, or `None`
    when the control or its device is unknown."""
    profile = _profile_of(data)
    control = _control_entry(hass, data)
    if profile is None or control is None or control.device_id is None:
        return None
    entries = [
        entry
        for entry in er.async_entries_for_device(er.async_get(hass), control.device_id, include_disabled_entities=True)
        if entry.platform == profile.platform
    ]
    return entries, unique_id_scope(control.unique_id, profile)


def _readings_of(hass: HomeAssistant, data: dict[str, Any], key: str) -> list[er.RegistryEntry]:
    """The charge control's own device's current sensors of one measured-current key, never a limit or a setting, the
    control's own connector's alone where it has any."""
    own = _own_device_entries(hass, data)
    profile = _profile_of(data)
    if own is None or profile is None:
        return []
    entries, scope = own
    found = [
        entry
        for entry in EntityMatcher(hass, entries, profile, scope=scope).find("sensor", (key,))
        if not is_setting_sensor(entry, key) and is_current_sensor(hass, entry)
    ]
    scoped = [entry for entry in found if scope and (entry.unique_id or "").lower().startswith(scope)]
    return scoped or found


def own_current_replacement(hass: HomeAssistant, data: dict[str, Any]) -> list[str] | None:
    """The charger's own measured-current sensors, one per key of its profile, where each key has exactly one on the
    charge control's own device and it is enabled; `None` otherwise (none, several, or a disabled one)."""
    profile = _profile_of(data)
    if profile is None or len(profile.current_sensor_keys) != _PHASES:
        return None
    chosen: list[str] = []
    for key in profile.current_sensor_keys:
        found = _readings_of(hass, data, key)
        if len(found) != 1 or found[0].disabled_by is not None:
            return None
        chosen.append(found[0].entity_id)
    return chosen if len(set(chosen)) == _PHASES else None


def _has_current_candidates(hass: HomeAssistant, data: dict[str, Any]) -> bool:
    """Whether the charge control's own device has any current sensor the person could choose for the charger."""
    profile = _profile_of(data)
    return profile is not None and any(_readings_of(hass, data, key) for key in profile.current_sensor_keys)


def _status_candidates(hass: HomeAssistant, data: dict[str, Any]) -> list[er.RegistryEntry]:
    """The charge control's own device's status sensors of the first status key of its profile that has any."""
    own = _own_device_entries(hass, data)
    profile = _profile_of(data)
    if own is None or profile is None or not profile.status_keys or not profile.charging_values:
        return []
    entries, scope = own
    matcher = EntityMatcher(hass, entries, profile, scope=scope)
    for key in profile.status_keys:
        found = matcher.find("sensor", (key,))
        if found:
            scoped = [entry for entry in found if scope and (entry.unique_id or "").lower().startswith(scope)]
            return scoped or found
    return []


def _status_missing(data: dict[str, Any]) -> bool:
    """Whether a detected charger of an integration whose other devices are no chargers (`PlatformProfile.device_keys`:
    a Zaptec installation, a Sigenergy plant), where detection could read the wrong device, was stored without a status
    sensor. Another charger stored without one keeps what it was set up with (a zappi added before its plug status was
    read is handed the sun only once it is added again)."""
    state = data.get(CONF_CHARGING_STATE)
    profile = _profile_of(data)
    return (
        data.get(CONF_MODE) == MODE_DETECTED
        and profile is not None
        and bool(profile.device_keys)
        and not (isinstance(state, dict) and state.get("entity_id"))
    )


def status_fill(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any] | None:
    """The status sensor to store for a detected charger that has none, where its own device has exactly one, enabled,
    of the first status key that matches; `None` otherwise."""
    if not _status_missing(data):
        return None
    found = _status_candidates(hass, data)
    if len(found) != 1 or found[0].disabled_by is not None:
        return None
    profile = _profile_of(data)
    assert profile is not None  # _status_candidates found one
    return {"entity_id": found[0].entity_id, "charging_values": list(profile.charging_values)}


def status_to_enable(hass: HomeAssistant, data: dict[str, Any]) -> str | None:
    """The one status sensor of a detected charger stored without one, where it is disabled: the person enables it and
    SpotNav reads it from the charger's next setup. `None` otherwise (none, several, or one already filled in)."""
    if not _status_missing(data):
        return None
    found = _status_candidates(hass, data)
    return found[0].entity_id if len(found) == 1 and found[0].disabled_by is not None else None


def _source_entity_ids(source: Any) -> list[Any]:
    if not isinstance(source, dict):
        return []
    entity_ids = source.get("entity_ids")
    if isinstance(entity_ids, dict):
        return list(entity_ids.values())
    return [source.get("entity_id")] if source.get("entity_id") else []


def _site_wiring(site: ConfigEntry | None, charger_entry_id: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    wiring_all = None if site is None else site.data.get(CONF_PHASE_WIRING)
    wiring = wiring_all.get(charger_entry_id) if isinstance(wiring_all, dict) else None
    if not isinstance(wiring_all, dict) or not isinstance(wiring, dict):
        return None
    return wiring_all, wiring


def dropped_current_issue_wanted(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Whether SpotNav stopped reading a charger's measured current that was no reading (`CONF_DROPPED_CURRENT_ENTITIES`)
    and the charger has had none chosen since, neither in its entry nor in its site's wiring."""
    if not entry.data.get(CONF_DROPPED_CURRENT_ENTITIES):
        return False
    if entry.data.get(CONF_CHARGER_CURRENT_ENTITIES):
        return False
    wiring = _site_wiring(site_for_charger(hass, entry.entry_id), entry.entry_id)
    return wiring is None or not wiring[1].get(CONF_MEASURED_CURRENT_SOURCE)


def wrong_device(hass: HomeAssistant, data: dict[str, Any]) -> bool:
    """Whether a detected charger's charge control is on a device of its integration that is no charger (Zaptec's
    Installation: `PlatformProfile.device_keys`)."""
    profile = _profile_of(data)
    control = _control_entry(hass, data)
    if data.get(CONF_MODE) != MODE_DETECTED or profile is None or not profile.device_keys:
        return False
    if control is None or control.device_id is None:
        return False
    entries = er.async_entries_for_device(er.async_get(hass), control.device_id, include_disabled_entities=True)
    return not any(
        entry.platform == profile.platform
        and entity_matches_keys(translation_key=entry.translation_key, unique_id=entry.unique_id, keys=profile.device_keys)
        for entry in entries
    )


#: The charger fields whose entity is never one of SpotNav's own.
_OWN_ENTITY_FIELDS: Final = (CONF_CHARGE_CONTROL, CONF_CURRENT_LIMIT, CONF_ENERGY_REGISTER_ENTITY, CONF_POWER_ENTITY)


def own_entities(hass: HomeAssistant, data: dict[str, Any]) -> list[str]:
    """The entities among a charger's control, current limit, energy register, power and status sensor that are
    SpotNav's own (its own charge current number never reaches the charger, its own energy sensor is no meter)."""
    registry = er.async_get(hass)
    state = data.get(CONF_CHARGING_STATE)
    candidates = [data.get(field) for field in _OWN_ENTITY_FIELDS]
    candidates.append(state.get("entity_id") if isinstance(state, dict) else None)
    found: list[str] = []
    for entity_id in candidates:
        entry = registry.async_get(entity_id) if isinstance(entity_id, str) and entity_id else None
        if entry is not None and entry.platform == DOMAIN and entry.entity_id not in found:
            found.append(entry.entity_id)
    return found


def _replacing(
    hass: HomeAssistant, data: dict[str, Any], stored: list[str], replacement: list[str], source: Any
) -> dict[str, str]:
    """`{entity: the charger's own sensor of its phase}` for the stored measured currents (by position) and for each
    entity of the charger's integration whose unique id ends in one of its profile's keys (an installation's
    `available_current_phase1` is phase 1's)."""
    moved = dict(zip(stored, replacement)) if len(stored) == _PHASES else {}
    profile = _profile_of(data)
    registry = er.async_get(hass)
    for entity_id in _source_entity_ids(source):
        entry = registry.async_get(entity_id)
        if entry is None or profile is None or entry.platform != profile.platform or entity_id in moved:
            continue
        uid = (entry.unique_id or "").lower()
        for key, own in zip(profile.current_sensor_keys, replacement):
            if uid.endswith(key.lower()):
                moved[entity_id] = own
                break
    return moved


@callback
def async_repair_charger_entities(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """At a charger's setup, before its controller reads the config: stop reading stored measured currents that are no
    reading, moving to the charger's own sensors where they are certain, and fill in a missing status sensor where it
    is certain (see above). Returns whether anything changed."""
    data = dict(entry.data)
    changes: dict[str, Any] = {}
    stored = data.get(CONF_CHARGER_CURRENT_ENTITIES)
    stored_list = list(stored) if isinstance(stored, list) else []
    site = site_for_charger(hass, entry.entry_id)
    wiring = _site_wiring(site, entry.entry_id)
    source = None if wiring is None else wiring[1].get(CONF_MEASURED_CURRENT_SOURCE)
    bad_stored = [entity_id for entity_id in stored_list if _no_reading(hass, data, entity_id)]
    bad_source = [entity_id for entity_id in _source_entity_ids(source) if _no_reading(hass, data, entity_id)]
    new_source: Any = source
    if bad_stored or bad_source:
        replacement = own_current_replacement(hass, data)
        dropped = list(dict.fromkeys([*bad_stored, *bad_source]))
        if bad_stored:
            changes[CONF_CHARGER_CURRENT_ENTITIES] = replacement or []
        if bad_source:
            # A source that cannot be moved for certain is read no more: the site then counts the charger unmeasured.
            new_source = (
                None if replacement is None else _site_source_moved(source, _replacing(hass, data, stored_list, replacement, source))
            )
        if replacement is None and _has_current_candidates(hass, data):
            changes[CONF_DROPPED_CURRENT_ENTITIES] = dropped
        _LOGGER.warning(
            "%s: %s is a setting or not the charger's own reading, never its measured current; %s",
            entry.title,
            ", ".join(dropped),
            f"reading the charger's own {', '.join(replacement)} instead" if replacement else "no longer read",
        )
    elif data.get(CONF_DROPPED_CURRENT_ENTITIES) and not dropped_current_issue_wanted(hass, entry):
        # A measured current was chosen since: the record of what was dropped has served.
        changes[CONF_DROPPED_CURRENT_ENTITIES] = None
    status = status_fill(hass, data)
    if status is not None:
        changes[CONF_CHARGING_STATE] = status
        _LOGGER.info("%s: no status sensor was stored; reading the charger's own %s", entry.title, status["entity_id"])
    if not changes and new_source is source:
        return False
    if changes:
        new_data = {**data, **changes}
        if new_data.get(CONF_DROPPED_CURRENT_ENTITIES) is None:
            new_data.pop(CONF_DROPPED_CURRENT_ENTITIES, None)
        hass.config_entries.async_update_entry(entry, data=new_data)
    if new_source is not source and site is not None and wiring is not None:
        wiring_all, charger_wiring = wiring
        charger_wiring = {**charger_wiring}
        if new_source is None:
            charger_wiring.pop(CONF_MEASURED_CURRENT_SOURCE, None)
        else:
            charger_wiring[CONF_MEASURED_CURRENT_SOURCE] = new_source
        hass.config_entries.async_update_entry(
            site, data={**site.data, CONF_PHASE_WIRING: {**wiring_all, entry.entry_id: charger_wiring}}
        )
        if site.state in _RUNNING_OR_STARTING:
            hass.async_create_task(_async_reload_site(hass, site.entry_id), f"reload site {site.entry_id}")
    return True
