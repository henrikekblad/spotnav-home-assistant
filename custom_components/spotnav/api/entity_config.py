"""The authenticated, admin-only entity-configuration commands: `spotnav/get_entity_config`,
`spotnav/update_entity_config`, `spotnav/choose_vehicle_soc` (a vehicle's state-of-charge sensor,
recorded as the same discovery decision the `confirm_vehicle_soc` service records; `null` returns
it to automatic detection) and `spotnav/update_vehicle` (a vehicle's battery size, consumption and onboard charger,
written by `vehicles/vehicle_properties.py`):

    {type: "spotnav/update_vehicle", api_version: 1, charger_id, vehicle_id,
     changes: {capacity_kwh?: 1..500 | null, consumption_kwh_per_10km?: > 0 | null, onboard_phases?: 1 | 3 | null,
               target_percent?: 0..100 | null, min_percent?: 10..80 in steps of 5 | null,
               wake_for_reading?: true | false | null},
     expected: {capacity_kwh?, consumption_kwh_per_10km?, onboard_phases?, target_percent?, min_percent?,
                wake_for_reading?}}

A user who is not an administrator may send `changes: {target_percent: <a number>}` and nothing else, for a car
that can charge at a charger whose `users_change_plan` is on (the Plan dialog's Save for a car that is not the
plan's); the answer's `config` is then `null`. Everything else is an administrator's.

`null` clears a property. `expected` holds what the caller last saw for the keys it names; a
mismatch is `spotnav_conflict` and nothing is written. The answer is the shared envelope plus
`vehicle` (the dashboard's `vehicles` row, `null` when unknown). Refusals: `spotnav_unsupported_api_version`
(an error frame), `spotnav_not_admin`, `spotnav_unknown_charger`, `spotnav_conflict`, and
`spotnav_invalid_value` with `field_errors` (`vehicle_id`/`unknown_vehicle`, `changes`/`invalid_changes`,
`capacity_kwh`/`invalid_capacity`, `consumption_kwh_per_10km`/`invalid_consumption`,
`onboard_phases`/`invalid_onboard_phases`, `target_percent`/`invalid_target`, `min_percent`/`invalid_min_percent`,
`wake_for_reading`/`invalid_wake_for_reading` (not a boolean) or `wake_unsupported` (turned on for a car whose
integration offers no wake and no fresh read), `<key>`/`unknown_field`, `expected`/`invalid_expected`).

They let the card choose every entity this integration uses (a charger's charge control, current
limit and energy register and, for a site charger, the site's main fuse, measurement mode,
per-phase meters, battery power sensor and maximum measurement age), validated by
`api/entity_fields.py`, the same pure functions the config/options flow calls.

* The charger names everything; the server resolves the site from it as `api/site_settings.py` does. Additive:
  `get_entity_config` and `update_entity_config` take `site_id` in place of `charger_id` (a site with or without a
  charger, for the shared settings popover): then only the scope "site" exists, and the answer's `charger_id` and
  `control` are `null`, its `vehicles` empty. An id that names no loaded site is `spotnav_unknown_site` /
  `spotnav_no_site`.
* A stale write is a `conflict`: `expected` maps field names to the last-seen values, and the
  current config travels back so the card converges.
* Failed validation answers `spotnav_invalid_value` with `field_errors` (`{"field", "code"}`);
  nothing is written unless every field passes.
* One write into `entry.data`, as the options flow does, then the same `async_reload`; a charger
  write re-resolves the OCPP connector target as `SpotNavChargingOptionsFlow` does. It never
  touches `active_control_enabled` (any unknown key is `unknown_field`). An unload never stops a
  charge or clears a stored plan or setting.
* Every outcome is one envelope, `not_admin` included, with the config re-read after any write.
* A charger's priority and its phase switching for solar are written without a reload: the site reads the
  priority from the entry on every recompute, the charger's controller the phase switching each time it decides
  (`ChargingController.phase_switching_option`). The webhook writes both through the same core: `update_charger_priority`
  (`async_webhook_update_charger_priority`), answering the dashboard's `charger_priority` block, and
  `update_phase_switching` (`async_webhook_update_phase_switching`), answering the webhook dashboard's
  `phase_switching` block.
* A site's import target (`import_target_kw`, kW, `null` or `""` clears it) is written without a reload too: it is
  read from the entry each time it is shown, and nothing in load balancing reads it. So is the heat pump's meter
  (`heat_meter_entity`, a power or energy sensor, `""` clears it; listed only while SpotNav cannot find it by itself):
  the house forecast reads it at its next refresh, which the write asks for.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any, Final

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback, HomeAssistant

from ..const import (
    CONF_BATTERY_AGGREGATE_POWER_ENTITY,
    CONF_BATTERY_DISCHARGE_POWER_ENTITY,
    CONF_HEAT_METER_ENTITY,
    CONF_CHARGE_CONTROL,
    CONF_CHARGER_ENTRY_IDS,
    CHARGER_PRIORITIES,
    CONF_CHARGER_PRIORITY,
    CONF_CONTROL_PATH,
    CONF_CURRENT_CONTROL,
    CONF_CURRENT_LIMIT,
    CONF_CURRENT_LIMIT_NONE,
    CONF_ENERGY_REGISTER_CHOSEN,
    CONF_ENERGY_REGISTER_NONE,
    CONF_DERIVED_ENTITIES,
    CONF_DIRECT_ENTITIES,
    CONF_SITE_CURRENT_SOURCE,
    CONF_ENERGY_REGISTER_ENTITY,
    CONF_POWER_ENTITY,
    CONF_GRID_POWER_SOURCE,
    CONF_IMPORT_TARGET_KW,
    CONF_MAIN_FUSE_A,
    CONF_MAX_AGE_S,
    CONF_MEASUREMENT_MODE,
    CONF_MODE,
    CONF_SAFETY_MARGIN_A,
    CONF_CHARGER_PHASES,
    CONF_PHASE_SWITCHING,
    CONF_VOLTAGE_BETWEEN_PHASES_V,
    MODE_DETECTED,
    MODE_OCPP,
)
from ..repairs import async_clear_vehicle_soc, async_record_vehicle_soc
from ..runtime import domain_data, preview_for, site_controller_for
from ..vehicles import vehicle_properties, vehicle_target
from ..vehicles.ocpp_identity import apply_target, resolve_target
from ..vehicles.vehicle_discovery import resolve_target_vehicle, soc_choices, valid_soc_choice
from ..vehicles.vehicle_wake import wake_supported
from .common import (
    ERROR_NOT_ADMIN,
    ERROR_UNSUPPORTED_VERSION,
    is_admin,
    lookup_charger,
    lookup_site,
    send_unsupported_version,
)
from .dashboard import (
    capture_charger_priority,
    capture_phase_switching,
    capture_vehicles,
    serialize_charger_priority,
    serialize_phase_switching,
    serialize_vehicle,
    site_binding,
)
from .entity_fields import (
    charger_control_descriptor,
    charger_field_descriptors,
    detected_control_path,
    charger_field_errors,
    CHARGER_FIELDS,
    current_charger_values,
    current_site_values,
    stored_site_current_source,
    derived_field,
    derived_fields,
    DERIVED_SUBFIELDS,
    direct_field,
    direct_fields,
    ERR_ENTITY_NOT_FOUND,
    ERR_INVALID_VALUE,
    ERR_UNKNOWN_FIELD,
    ERR_UNKNOWN_VEHICLE,
    FIELD_APPLY_DETECTION,
    FIELD_BATTERY_AGGREGATE_POWER,
    FIELD_BATTERY_DISCHARGE_POWER,
    FIELD_HEAT_METER,
    FIELD_CHARGE_CONTROL,
    FIELD_CHARGER_PRIORITY,
    CURRENT_LIMIT_NONE,
    FIELD_CURRENT_LIMIT,
    FIELD_ENERGY_REGISTER,
    FIELD_POWER_ENTITY,
    FIELD_GRID_POWER_SOURCE_EXPORT,
    FIELD_GRID_POWER_SOURCE_POWER,
    FIELD_MAIN_FUSE_A,
    FIELD_MAX_AGE_S,
    FIELD_MEASUREMENT_MODE,
    FIELD_IMPORT_TARGET_KW,
    FIELD_SAFETY_MARGIN_A,
    FIELD_VEHICLE_SOC,
    FIELD_CHARGER_PHASES,
    FIELD_PHASE_SWITCHING,
    FIELD_VOLTAGE_BETWEEN_PHASES,
    FieldError,
    FLAG_FIELDS,
    PHASES,
    resolve_detection_candidate,
    site_field_descriptors,
    site_field_errors,
    site_fixed_fields,
    site_measurement_info,
    vehicle_soc_vehicles,
)
from ..site.charger_current_offer import apply_charger_current_offer, ChargerCurrentOffer
from ..planning.first_run import site_for_charger
from ..site.priority import members, with_charger_priority
from ..site.priority_store import charger_priority_value, site_order, store_order
from ..site.site_detection import (
    apply_battery_candidate,
    apply_meter_candidate,
    BatteryCandidate,
    enable_disabled_entities,
)

#: `wake_for_reading` turned on for a car whose integration offers no wake (`vehicle_wake.WAKE_METHODS`) and no fresh
#: read at a plug-in (`vehicle_wake.FRESH_READ_METHODS`).
ERR_WAKE_UNSUPPORTED: Final = "wake_unsupported"


_LOGGER = logging.getLogger(__name__)

ENTITY_CONFIG_API_VERSION: Final = 1

ERROR_NO_SITE: Final = "spotnav_no_site"
ERROR_CONFLICT: Final = "spotnav_conflict"
ERROR_INVALID_VALUE: Final = "spotnav_invalid_value"

_SCOPES: Final = ("charger", "site")
#: Charger fields read from the entry when they are used, so a write of only these needs no reload.
_NO_RELOAD_CHARGER_FIELDS: Final = frozenset({FIELD_CHARGER_PRIORITY, FIELD_PHASE_SWITCHING})
#: Site fields read from the entry when they are used (the import target is only measured against), so a write of
#: only these needs no reload: load balancing keeps running untouched.
_NO_RELOAD_SITE_FIELDS: Final = frozenset({FIELD_IMPORT_TARGET_KW, FIELD_HEAT_METER})


class EntityConfigRefusal(Exception):
    """A stable-code refusal, carrying the re-read config (`None` before any charger resolved)."""

    #: `spotnav/update_vehicle` only: the vehicle's row as it stands (`None` when unknown).
    vehicle: dict[str, Any] | None = None

    def __init__(
        self,
        code: str,
        config: dict[str, Any] | None = None,
        field_errors: list[FieldError] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.config = config
        self.field_errors = field_errors or []


def _resolve_charger(hass: HomeAssistant, charger_id: Any) -> ConfigEntry:
    """The loaded charger entry, or an `EntityConfigRefusal` carrying the dashboard's own code."""
    entry, code = lookup_charger(hass, charger_id)
    if entry is None:
        raise EntityConfigRefusal(code)
    return entry


def _resolve_site(hass: HomeAssistant, site_id: Any) -> ConfigEntry:
    """The loaded site entry, or an `EntityConfigRefusal` with `lookup_site`'s code."""
    entry, code = lookup_site(hass, site_id)
    if entry is None:
        raise EntityConfigRefusal(code or ERROR_NO_SITE)
    return entry


def _site_info(hass: HomeAssistant, site_entry: ConfigEntry) -> dict[str, Any]:
    return {
        "name": site_entry.title,
        "charger_count": len(site_entry.data.get(CONF_CHARGER_ENTRY_IDS) or []),
        **site_measurement_info(hass, site_entry),
    }


def read_site_entity_config(hass: HomeAssistant, site_entry: ConfigEntry) -> dict[str, Any]:
    """The config block for a site named by its own id: the site's fields alone, no charger."""
    return {
        "charger_id": None,
        "site": _site_info(hass, site_entry),
        "fields": site_field_descriptors(hass, site_entry),
        "vehicles": [],
        "control": None,
    }


def read_entity_config(hass: HomeAssistant, charger: ConfigEntry) -> dict[str, Any]:
    """The config block both commands answer with, read fresh right now."""
    site_entry = site_binding(hass, charger.entry_id)
    fields = charger_field_descriptors(hass, charger)
    site: dict[str, Any] | None = None
    if site_entry is not None:
        fields += site_field_descriptors(hass, site_entry)
        site = _site_info(hass, site_entry)
    return {
        "charger_id": charger.entry_id,
        "site": site,
        "fields": fields,
        "vehicles": vehicle_soc_vehicles(hass),
        "control": charger_control_descriptor(hass, charger),
    }


def _same(field: str, current: Any, expected: Any) -> bool:
    if field == FIELD_IMPORT_TARGET_KW and (current is None or expected is None or expected == ""):
        return current is None and (expected is None or expected == "")
    if field in (FIELD_MAIN_FUSE_A, FIELD_SAFETY_MARGIN_A, FIELD_MAX_AGE_S, FIELD_IMPORT_TARGET_KW):
        try:
            return float(current) == float(expected)
        except (TypeError, ValueError):
            return False
    return current == expected


def _write_charger(hass: HomeAssistant, entry: ConfigEntry, changes: dict[str, Any]) -> bool:
    """Merge `changes` into the charger's data the way `SpotNavChargingOptionsFlow` does."""
    updated = dict(entry.data)
    if FIELD_CHARGE_CONTROL in changes:
        updated[CONF_CHARGE_CONTROL] = changes[FIELD_CHARGE_CONTROL]
    if FIELD_CURRENT_LIMIT in changes:
        if changes[FIELD_CURRENT_LIMIT] == CURRENT_LIMIT_NONE:
            # "None": no entity, no current control, and the automatic lookup is switched off.
            updated[CONF_CURRENT_LIMIT] = ""
            updated[CONF_CURRENT_CONTROL] = ""
            updated[CONF_CURRENT_LIMIT_NONE] = True
        else:
            updated[CONF_CURRENT_LIMIT] = changes[FIELD_CURRENT_LIMIT] or ""
            updated.pop(CONF_CURRENT_LIMIT_NONE, None)
    if FIELD_ENERGY_REGISTER in changes:
        if changes[FIELD_ENERGY_REGISTER] == CURRENT_LIMIT_NONE:
            # "None": no register, and none looked up or detected again (`energy_register.py`).
            updated[CONF_ENERGY_REGISTER_ENTITY] = ""
            updated[CONF_ENERGY_REGISTER_NONE] = True
            updated.pop(CONF_ENERGY_REGISTER_CHOSEN, None)
        else:
            # An entity, or "" for the one SpotNav finds itself.
            chosen = changes[FIELD_ENERGY_REGISTER] or ""
            if not chosen:
                updated.pop(CONF_ENERGY_REGISTER_CHOSEN, None)
            elif chosen != entry.data.get(CONF_ENERGY_REGISTER_ENTITY):
                # A person's own register is never replaced by detection.
                updated[CONF_ENERGY_REGISTER_CHOSEN] = True
            updated[CONF_ENERGY_REGISTER_ENTITY] = chosen
            updated.pop(CONF_ENERGY_REGISTER_NONE, None)
    if FIELD_POWER_ENTITY in changes:
        # Stored only while set, so a charger without one keeps exactly its old data.
        if changes[FIELD_POWER_ENTITY]:
            updated[CONF_POWER_ENTITY] = changes[FIELD_POWER_ENTITY]
        else:
            updated.pop(CONF_POWER_ENTITY, None)
    if FIELD_VOLTAGE_BETWEEN_PHASES in changes:
        updated[CONF_VOLTAGE_BETWEEN_PHASES_V] = int(changes[FIELD_VOLTAGE_BETWEEN_PHASES])
    if FIELD_CHARGER_PHASES in changes:
        updated[CONF_CHARGER_PHASES] = int(changes[FIELD_CHARGER_PHASES])
    if FIELD_CHARGER_PRIORITY in changes:
        # Not read from the charger once a list is stored: an older app's write moves the charger in the site's
        # priority list (`priority.with_charger_priority`), which writes every member's old value derived from it.
        site = site_for_charger(hass, entry.entry_id)
        if site is not None:
            order = site_order(hass, site)
            shown = {member: charger_priority_value(hass, site, member) for member in members(site.data)}
            value = changes[FIELD_CHARGER_PRIORITY]
            if shown.get(entry.entry_id) != value:
                # Stored whenever the value changes, also where the order does not (A "first" over B "normal"
                # keeps [A, B], but B must now give way first): the list, and the classes the app reads back.
                moved = with_charger_priority(order, entry.entry_id, value, shown)
                store_order(hass, site, moved, {**shown, entry.entry_id: value})
        # The old value the list stored (derived, for a downgrade) is kept; none without a site.
        if site is not None and CONF_CHARGER_PRIORITY in entry.data:
            updated[CONF_CHARGER_PRIORITY] = entry.data[CONF_CHARGER_PRIORITY]
        else:
            updated.pop(CONF_CHARGER_PRIORITY, None)
    if FIELD_PHASE_SWITCHING in changes:
        # Stored only while on, so a charger left alone keeps exactly its old data.
        if changes[FIELD_PHASE_SWITCHING]:
            updated[CONF_PHASE_SWITCHING] = True
        else:
            updated.pop(CONF_PHASE_SWITCHING, None)
    if entry.data.get(CONF_MODE) == MODE_OCPP:
        apply_target(
            updated,
            resolve_target(hass, charge_control=updated[CONF_CHARGE_CONTROL]),
        )
    if entry.data.get(CONF_MODE) == MODE_DETECTED and FIELD_CHARGE_CONTROL in changes:
        # The path follows the entity; `charger_field_errors` already refused one it cannot follow.
        updated[CONF_CONTROL_PATH] = detected_control_path(hass, entry, updated[CONF_CHARGE_CONTROL])
    if updated == dict(entry.data):
        return False
    hass.config_entries.async_update_entry(entry, data=updated)
    return True


def _apply_detection(
    hass: HomeAssistant, entry: ConfigEntry, data: dict[str, Any], candidate_id: Any
) -> dict[str, Any]:
    """`data` with the detected meter or battery, or a charger's own current sensors, `candidate_id` names
    applied, enabling the entities the candidate uses that their integration ships disabled (never one a
    person disabled)."""
    candidate = resolve_detection_candidate(hass, entry, candidate_id)
    if candidate is None:  # validated just before; defensive
        return data
    enable_disabled_entities(hass, candidate.disabled_entity_ids)
    if isinstance(candidate, ChargerCurrentOffer):
        return apply_charger_current_offer(data, candidate)
    if isinstance(candidate, BatteryCandidate):
        return apply_battery_candidate(data, candidate)
    return apply_meter_candidate(data, candidate)


def _write_site(hass: HomeAssistant, entry: ConfigEntry, changes: dict[str, Any]) -> bool:
    """Merge `changes` into the site's data. Only the fields named are touched (unlike the wizard), so
    a narrow edit never discards the inactive mode's stored meters.
    """
    updated = dict(entry.data)
    if FIELD_APPLY_DETECTION in changes:
        updated = _apply_detection(hass, entry, updated, changes[FIELD_APPLY_DETECTION])
    if FIELD_MAIN_FUSE_A in changes:
        updated[CONF_MAIN_FUSE_A] = float(changes[FIELD_MAIN_FUSE_A])
    if FIELD_SAFETY_MARGIN_A in changes:
        updated[CONF_SAFETY_MARGIN_A] = float(changes[FIELD_SAFETY_MARGIN_A])
    if FIELD_MAX_AGE_S in changes:
        updated[CONF_MAX_AGE_S] = float(changes[FIELD_MAX_AGE_S])
    if FIELD_IMPORT_TARGET_KW in changes:
        target = changes[FIELD_IMPORT_TARGET_KW]
        if target is None or target == "":
            updated.pop(CONF_IMPORT_TARGET_KW, None)
        else:
            updated[CONF_IMPORT_TARGET_KW] = float(target)
    if FIELD_MEASUREMENT_MODE in changes:
        updated[CONF_MEASUREMENT_MODE] = changes[FIELD_MEASUREMENT_MODE]
    if FIELD_VOLTAGE_BETWEEN_PHASES in changes:
        updated[CONF_VOLTAGE_BETWEEN_PHASES_V] = int(changes[FIELD_VOLTAGE_BETWEEN_PHASES])
    if FIELD_BATTERY_AGGREGATE_POWER in changes:
        updated[CONF_BATTERY_AGGREGATE_POWER_ENTITY] = changes[FIELD_BATTERY_AGGREGATE_POWER] or ""
    if FIELD_BATTERY_DISCHARGE_POWER in changes:
        updated[CONF_BATTERY_DISCHARGE_POWER_ENTITY] = changes[FIELD_BATTERY_DISCHARGE_POWER] or ""
    if FIELD_HEAT_METER in changes:
        updated[CONF_HEAT_METER_ENTITY] = changes[FIELD_HEAT_METER] or ""
    for flag_field, key in FLAG_FIELDS.items():
        if flag_field in changes:
            updated[key] = bool(changes[flag_field])
    if FIELD_GRID_POWER_SOURCE_POWER in changes or FIELD_GRID_POWER_SOURCE_EXPORT in changes:
        current = current_site_values(entry)
        power = changes.get(FIELD_GRID_POWER_SOURCE_POWER, current[FIELD_GRID_POWER_SOURCE_POWER])
        export = changes.get(FIELD_GRID_POWER_SOURCE_EXPORT, current[FIELD_GRID_POWER_SOURCE_EXPORT])
        if power:
            updated[CONF_GRID_POWER_SOURCE] = {"power": power, **({"power_export": export} if export else {})}
        else:
            # Cleared: the export half goes with it (validation refused an export alone).
            updated.pop(CONF_GRID_POWER_SOURCE, None)
    if any(direct_field(phase) in changes for phase in PHASES):
        # Entities named for the phases replace a stored current source (validation required L1, or all three). A
        # phase cleared is no phase: a single-phase supply stores L1 alone (`core.electric.site_phase_count`).
        replaced = stored_site_current_source(entry) is not None
        direct = {} if replaced else dict(entry.data.get(CONF_DIRECT_ENTITIES) or {})
        for phase in PHASES:
            if direct_field(phase) in changes:
                if changes[direct_field(phase)]:
                    direct[phase] = changes[direct_field(phase)]
                else:
                    direct.pop(phase, None)
        updated[CONF_DIRECT_ENTITIES] = direct
        if replaced:
            updated.pop(CONF_SITE_CURRENT_SOURCE, None)
    if any(derived_field(phase, sub) in changes for phase in PHASES for sub in DERIVED_SUBFIELDS):
        derived = {phase: dict(values) for phase, values in (entry.data.get(CONF_DERIVED_ENTITIES) or {}).items()}
        for phase in PHASES:
            for sub in DERIVED_SUBFIELDS:
                key = derived_field(phase, sub)
                if key in changes:
                    if changes[key]:
                        derived.setdefault(phase, {})[sub] = changes[key]
                    else:
                        # An optional source cleared: drop the key, so the fuse check falls back
                        # to the next basis rather than reading an empty id.
                        derived.setdefault(phase, {}).pop(sub, None)
        # A phase with nothing left is no phase (a single-phase supply's L2 and L3).
        updated[CONF_DERIVED_ENTITIES] = {phase: values for phase, values in derived.items() if values}
    if updated == dict(entry.data):
        return False
    hass.config_entries.async_update_entry(entry, data=updated)
    return True


async def async_get_entity_config(hass: HomeAssistant, charger_id: Any, site_id: Any = None) -> dict[str, Any]:
    if site_id is not None:
        return read_site_entity_config(hass, _resolve_site(hass, site_id))
    charger = _resolve_charger(hass, charger_id)
    return read_entity_config(hass, charger)


async def async_update_entity_config(
    hass: HomeAssistant,
    charger_id: Any,
    *,
    scope: Any,
    expected: Any,
    changes: Any,
    site_id: Any = None,
) -> dict[str, Any]:
    """Resolve, validate, compare-and-set, write at most once, answer with the re-read config. With `site_id` the
    site is named directly and only the scope "site" exists."""
    site_named = _resolve_site(hass, site_id) if site_id is not None else None
    charger = None if site_named is not None else _resolve_charger(hass, charger_id)

    def _reread() -> dict[str, Any]:
        if site_named is not None:
            return read_site_entity_config(hass, site_named)
        assert charger is not None
        return read_entity_config(hass, charger)

    def _refuse(code: str, errors: list[FieldError] | None = None) -> EntityConfigRefusal:
        return EntityConfigRefusal(code, _reread(), errors)

    if scope not in _SCOPES or not isinstance(changes, dict) or not changes or not isinstance(expected, dict):
        raise _refuse(ERROR_INVALID_VALUE)
    if site_named is not None and scope != "site":
        raise _refuse(ERROR_INVALID_VALUE)

    if scope == "site":
        target = site_named if site_named is not None else site_binding(hass, charger.entry_id)  # type: ignore[union-attr]
        if target is None:
            raise EntityConfigRefusal(ERROR_NO_SITE)
        current = current_site_values(target)
        known = set(site_fixed_fields()) | set(direct_fields()) | set(derived_fields())
    else:
        assert charger is not None
        target = charger
        current = current_charger_values(charger, hass)
        known = set(CHARGER_FIELDS)

    unknown = [FieldError(str(key), ERR_UNKNOWN_FIELD) for key in changes if key not in known]
    unknown += [FieldError(str(key), ERR_UNKNOWN_FIELD) for key in expected if key not in known]
    if unknown:
        raise _refuse(ERROR_INVALID_VALUE, unknown)

    for key, value in expected.items():
        if key not in current or not _same(key, current[key], value):
            raise _refuse(ERROR_CONFLICT)

    if scope == "site":
        errors = site_field_errors(hass, entry=target, changes=changes)
    else:
        errors = charger_field_errors(hass, entry=target, changes=changes)
    if errors:
        raise _refuse(ERROR_INVALID_VALUE, errors)

    written = _write_site(hass, target, changes) if scope == "site" else _write_charger(hass, target, changes)
    no_reload = _NO_RELOAD_CHARGER_FIELDS if scope == "charger" else _NO_RELOAD_SITE_FIELDS
    if written and not set(changes) <= no_reload:
        # Same reload the options flows perform: neither entry kind has an update listener.
        await hass.config_entries.async_reload(target.entry_id)
    elif written and FIELD_HEAT_METER in changes and (site := site_controller_for(hass, target.entry_id)) is not None:
        # The house forecast reads the meter at its refresh: at the next reading, not the next hour.
        site.house_forecast.request_refresh()
    return _reread()


async def async_set_vehicle_soc(
    hass: HomeAssistant, charger_id: Any, *, vehicle_id: Any, entity_id: Any
) -> dict[str, Any]:
    """Choose which sensor is `vehicle_id`'s state of charge, or (`entity_id` `None`) go back to
    automatic detection, through the discovery decision itself.

    The charger only authenticates and receives the re-read config; the vehicle is a system-wide
    device (`vehicle_discovery.soc_choices`). Nothing is written unless the pair is valid.
    """
    charger = _resolve_charger(hass, charger_id)

    def _refuse(code: str, field_code: str) -> EntityConfigRefusal:
        return EntityConfigRefusal(
            code, read_entity_config(hass, charger), [FieldError(FIELD_VEHICLE_SOC, field_code)]
        )

    if not isinstance(vehicle_id, str) or not any(c.id == vehicle_id for c in soc_choices(hass)):
        raise _refuse(ERROR_INVALID_VALUE, ERR_UNKNOWN_VEHICLE)
    store = domain_data(hass).decision_store
    if store is None:
        raise _refuse(ERROR_INVALID_VALUE, ERR_UNKNOWN_VEHICLE)
    if entity_id is None:
        await async_clear_vehicle_soc(hass, store, vehicle_id)
    elif valid_soc_choice(hass, vehicle_id, entity_id):
        await async_record_vehicle_soc(hass, store, vehicle_id, entity_id)
    else:
        raise _refuse(ERROR_INVALID_VALUE, ERR_ENTITY_NOT_FOUND)
    return read_entity_config(hass, charger)


def _vehicle_row(hass: HomeAssistant, entry_id: str, vehicle_id: Any) -> dict[str, Any] | None:
    """The vehicle's row as the dashboard's `vehicles` states it, read now, or `None`."""
    store = domain_data(hass).auto_store
    settings = None if store is None else store.settings(entry_id)
    vehicles, _ = capture_vehicles(hass, entry_id, settings)
    return next((serialize_vehicle(v) for v in vehicles if v.id == vehicle_id), None)


async def async_update_vehicle(
    hass: HomeAssistant,
    charger_id: Any,
    *,
    vehicle_id: Any,
    changes: Any,
    expected: Any,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Write a vehicle's own properties through `vehicle_properties`, or refuse by stable code.

    Returns `(config, vehicle_row)`. Validation and the conflict check come first. The charger
    authenticates and names the fallback consumption; a planned vehicle's chargers recalculate afterwards.
    """
    charger = _resolve_charger(hass, charger_id)
    entry_id = charger.entry_id

    def _refuse(code: str, errors: list[FieldError]) -> EntityConfigRefusal:
        refusal = EntityConfigRefusal(code, read_entity_config(hass, charger), errors)
        refusal.vehicle = _vehicle_row(hass, entry_id, vehicle_id)
        return refusal

    store = domain_data(hass).decision_store
    if store is None or not isinstance(vehicle_id, str) or not any(
        c.id == vehicle_id for c in resolve_target_vehicle(hass, None)[1]
    ):
        raise _refuse(ERROR_INVALID_VALUE, [FieldError("vehicle_id", ERR_UNKNOWN_VEHICLE)])
    errors = vehicle_properties.validate_changes(changes)
    if (
        not errors
        and changes.get(vehicle_properties.KEY_WAKE) is True
        and not wake_supported(hass, vehicle_id)
    ):
        errors = {vehicle_properties.KEY_WAKE: ERR_WAKE_UNSUPPORTED}
    if errors:
        raise _refuse(ERROR_INVALID_VALUE, [FieldError(k, c) for k, c in errors.items()])
    if expected is not None and (
        not isinstance(expected, dict) or set(expected) - set(vehicle_properties.PROPERTY_KEYS)
    ):
        raise _refuse(ERROR_INVALID_VALUE, [FieldError("expected", "invalid_expected")])
    row = _vehicle_row(hass, entry_id, vehicle_id) or {}
    seen = {
        vehicle_properties.KEY_CAPACITY: row.get("capacity_kwh"),
        vehicle_properties.KEY_CONSUMPTION: row.get("consumption_kwh_per_10km"),
        vehicle_properties.KEY_ONBOARD_PHASES: row.get("onboard_phases"),
        vehicle_properties.KEY_TARGET: row.get("target_percent"),
        vehicle_properties.KEY_MIN: row.get("min_percent"),
        vehicle_properties.KEY_WAKE: row.get("wake_for_reading"),
    }
    if any(seen[key] != value for key, value in (expected or {}).items()):
        raise _refuse(ERROR_CONFLICT, [])
    before = vehicle_properties.stored_properties(hass, vehicle_id)
    after = await vehicle_properties.async_update_vehicle_properties(
        hass, store, vehicle_id, changes
    )
    if after.target_percent != before.target_percent:
        # The car's target is the same at every charger: those planning for it take it (and recalculate).
        vehicle_target.note_target(hass, vehicle_id, after.target_percent)
        await vehicle_target.async_spread(hass, vehicle_id)
    if replace(after, wake_for_reading=False) != replace(before, wake_for_reading=False):
        # The wake changes no plan.
        await _recalculate_planners_for(hass, vehicle_id)
    return read_entity_config(hass, charger), _vehicle_row(hass, entry_id, vehicle_id)


async def _recalculate_planners_for(hass: HomeAssistant, vehicle_id: str) -> None:
    """Plan again on every charger whose planned vehicle this is: its need or distance moved."""
    store = domain_data(hass).auto_store
    if store is None:
        return
    for entry_id in store.entry_ids():
        if vehicle_properties.resolved_vehicle_id(hass, entry_id) != vehicle_id:
            continue
        controller = preview_for(hass, entry_id)
        if controller is not None:
            hass.async_create_task(controller.async_recalculate())


def _envelope(config: dict[str, Any] | None, **extra: Any) -> dict[str, Any]:
    return {
        "api_version": ENTITY_CONFIG_API_VERSION,
        "ok": True,
        "error": None,
        "field_errors": [],
        "config": config,
        **extra,
    }


def _failure(
    code: str,
    config: dict[str, Any] | None,
    field_errors: list[FieldError] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "api_version": ENTITY_CONFIG_API_VERSION,
        "ok": False,
        "error": code,
        "field_errors": [error.as_dict() for error in field_errors or []],
        "config": config,
        **extra,
    }


def _version_ok(connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> bool:
    if msg.get("api_version") == ENTITY_CONFIG_API_VERSION:
        return True
    send_unsupported_version(connection, msg, ENTITY_CONFIG_API_VERSION)
    return False


@websocket_api.websocket_command(
    {
        vol.Required("type"): "spotnav/get_entity_config",
        vol.Optional("api_version"): object,
        vol.Optional("charger_id"): object,
        vol.Optional("site_id"): object,
    }
)
@websocket_api.async_response
async def websocket_get_entity_config(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Read the charger's (and its site's) entity choices. Admin only, in the envelope."""
    if not _version_ok(connection, msg):
        return
    if not is_admin(connection):
        connection.send_result(msg["id"], _failure(ERROR_NOT_ADMIN, None))
        return
    try:
        config = await async_get_entity_config(hass, msg.get("charger_id"), msg.get("site_id"))
    except EntityConfigRefusal as refusal:
        connection.send_result(msg["id"], _failure(refusal.code, refusal.config))
        return
    connection.send_result(msg["id"], _envelope(config))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "spotnav/update_entity_config",
        vol.Optional("api_version"): object,
        vol.Optional("charger_id"): object,
        vol.Optional("site_id"): object,
        vol.Optional("scope"): object,
        vol.Optional("expected"): object,
        vol.Optional("changes"): object,
    }
)
@websocket_api.async_response
async def websocket_update_entity_config(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Change one scope's entity choices. Admin only; every outcome is the same envelope."""
    if not _version_ok(connection, msg):
        return
    if not is_admin(connection):
        connection.send_result(msg["id"], _failure(ERROR_NOT_ADMIN, None))
        return
    try:
        config = await async_update_entity_config(
            hass,
            msg.get("charger_id"),
            scope=msg.get("scope"),
            expected=msg.get("expected"),
            changes=msg.get("changes"),
            site_id=msg.get("site_id"),
        )
    except EntityConfigRefusal as refusal:
        connection.send_result(
            msg["id"], _failure(refusal.code, refusal.config, refusal.field_errors)
        )
        return
    connection.send_result(msg["id"], _envelope(config))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "spotnav/choose_vehicle_soc",
        vol.Optional("api_version"): object,
        vol.Optional("charger_id"): object,
        vol.Optional("vehicle_id"): object,
        vol.Optional("entity_id"): object,
    }
)
@websocket_api.async_response
async def websocket_set_vehicle_soc(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Confirm (or, with `entity_id: null`, forget) a vehicle's state-of-charge sensor. Admin only."""
    if not _version_ok(connection, msg):
        return
    if not is_admin(connection):
        connection.send_result(msg["id"], _failure(ERROR_NOT_ADMIN, None))
        return
    try:
        config = await async_set_vehicle_soc(
            hass,
            msg.get("charger_id"),
            vehicle_id=msg.get("vehicle_id"),
            entity_id=msg.get("entity_id"),
        )
    except EntityConfigRefusal as refusal:
        connection.send_result(
            msg["id"], _failure(refusal.code, refusal.config, refusal.field_errors)
        )
        return
    connection.send_result(msg["id"], _envelope(config))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "spotnav/update_vehicle",
        vol.Optional("api_version"): object,
        vol.Optional("charger_id"): object,
        vol.Optional("vehicle_id"): object,
        vol.Optional("changes"): object,
        vol.Optional("expected"): object,
    }
)
@websocket_api.async_response
async def websocket_update_vehicle(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Change a vehicle's own properties. An administrator's; envelope plus `vehicle`.

    A user who is not an administrator may write a car's target alone, where the charger's `users_change_plan`
    allows it: the Plan dialog saves another car's target here, and its own car's through the settings, which
    that user may already write. Their answer carries no `config` (entity configuration stays an administrator's).
    """
    if not _version_ok(connection, msg):
        return
    admin = is_admin(connection)
    if not admin and not _plans_a_target(hass, msg.get("charger_id"), msg.get("vehicle_id"), msg.get("changes")):
        connection.send_result(msg["id"], _failure(ERROR_NOT_ADMIN, None, vehicle=None))
        return
    try:
        config, vehicle = await async_update_vehicle(
            hass,
            msg.get("charger_id"),
            vehicle_id=msg.get("vehicle_id"),
            changes=msg.get("changes"),
            expected=msg.get("expected"),
        )
    except EntityConfigRefusal as refusal:
        connection.send_result(
            msg["id"],
            _failure(refusal.code, refusal.config if admin else None, refusal.field_errors, vehicle=refusal.vehicle),
        )
        return
    connection.send_result(msg["id"], _envelope(config if admin else None, vehicle=vehicle))


def _plans_a_target(hass: HomeAssistant, charger_id: Any, vehicle_id: Any, changes: Any) -> bool:
    """Whether `changes` sets a target and nothing else, for a car that can charge at a charger whose plan its users
    may change: what such a user may already save in that charger's Plan dialog."""
    if (
        not isinstance(changes, dict)
        or set(changes) != {vehicle_properties.KEY_TARGET}
        or changes[vehicle_properties.KEY_TARGET] is None
    ):
        return False
    store = domain_data(hass).auto_store
    if store is None or not isinstance(charger_id, str) or charger_id not in store.entry_ids():
        return False
    settings = store.settings(charger_id)
    return settings.users_change_plan and any(
        c.id == vehicle_id for c in resolve_target_vehicle(hass, None, settings.vehicle_ids)[1]
    )


def _webhook_status(code: str | None) -> int:
    """The HTTP status a webhook answer carries for an envelope's stable code."""
    if code is None:
        return 200
    return 409 if code == ERROR_CONFLICT else 400


async def _async_webhook_write(
    hass: HomeAssistant,
    entry: ConfigEntry,
    payload: dict[str, Any],
    *,
    with_vehicle: bool,
    write: Any,
) -> tuple[int, dict[str, Any]]:
    """Run one of this module's shared write cores for a webhook and shape its answer.

    The webhook twin of the WebSocket handlers: same core, same envelope, except that the charger is
    the webhook's own entry and `config` is always `null`, because the webhook secret must not read
    which entities this integration controls (entity configuration is admin-only, WebSocket-only).
    """
    version = payload.get("api_version")
    extra: dict[str, Any] = {"vehicle": None} if with_vehicle else {}
    if version is not None and (isinstance(version, bool) or version != ENTITY_CONFIG_API_VERSION):
        return 400, _failure(ERROR_UNSUPPORTED_VERSION, None, **extra)
    try:
        config, vehicle = await write(entry.entry_id)
    except EntityConfigRefusal as refusal:
        failure_extra = {"vehicle": refusal.vehicle} if with_vehicle else {}
        return _webhook_status(refusal.code), _failure(
            refusal.code, None, refusal.field_errors, **failure_extra
        )
    del config
    return 200, _envelope(None, **({"vehicle": vehicle} if with_vehicle else {}))


async def async_webhook_update_vehicle(
    hass: HomeAssistant, entry: ConfigEntry, payload: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """`update_vehicle` over the webhook, through `async_update_vehicle`."""

    async def write(charger_id: str) -> tuple[Any, Any]:
        return await async_update_vehicle(
            hass,
            charger_id,
            vehicle_id=payload.get("vehicle_id"),
            changes=payload.get("changes"),
            expected=payload.get("expected"),
        )

    return await _async_webhook_write(hass, entry, payload, with_vehicle=True, write=write)


def _priority_answer(
    hass: HomeAssistant,
    entry: ConfigEntry,
    code: str | None,
    field_errors: list[FieldError] | None = None,
) -> tuple[int, dict[str, Any]]:
    """`update_charger_priority`'s envelope: the shared one without `config`, with the charger's
    `charger_priority` block re-read now (`null` for a charger on no site)."""
    block = serialize_charger_priority(capture_charger_priority(hass, entry), can_act=True)
    body = {
        "api_version": ENTITY_CONFIG_API_VERSION,
        "ok": code is None,
        "error": code,
        "field_errors": [error.as_dict() for error in field_errors or []],
        "charger_priority": block,
    }
    return _webhook_status(code), body


async def async_webhook_update_charger_priority(
    hass: HomeAssistant, entry: ConfigEntry, payload: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """`update_charger_priority` over the webhook: `{"priority", "expected"}`, both one of "first",
    "normal" or "last", where `expected` is the value the caller last saw (a mismatch is
    `spotnav_conflict` and nothing is written). Validated and written by `async_update_entity_config`'s
    own core for the one field `charger_priority`; refused with `spotnav_no_site` for a charger on no
    site. Returns `(http_status, body)`.
    """
    version = payload.get("api_version")
    if version is not None and (isinstance(version, bool) or version != ENTITY_CONFIG_API_VERSION):
        return _priority_answer(hass, entry, ERROR_UNSUPPORTED_VERSION)
    if site_binding(hass, entry.entry_id) is None:
        return _priority_answer(hass, entry, ERROR_NO_SITE)
    expected = payload.get("expected")
    if not isinstance(expected, str) or expected not in CHARGER_PRIORITIES:
        return _priority_answer(
            hass, entry, ERROR_INVALID_VALUE, [FieldError("expected", ERR_INVALID_VALUE)]
        )
    if "priority" not in payload:
        return _priority_answer(
            hass, entry, ERROR_INVALID_VALUE, [FieldError(FIELD_CHARGER_PRIORITY, ERR_INVALID_VALUE)]
        )
    try:
        await async_update_entity_config(
            hass,
            entry.entry_id,
            scope="charger",
            expected={FIELD_CHARGER_PRIORITY: expected},
            changes={FIELD_CHARGER_PRIORITY: payload["priority"]},
        )
    except EntityConfigRefusal as refusal:
        return _priority_answer(hass, entry, refusal.code, refusal.field_errors)
    return _priority_answer(hass, entry, None)


def _phase_switching_answer(
    hass: HomeAssistant,
    entry: ConfigEntry,
    code: str | None,
    field_errors: list[FieldError] | None = None,
) -> tuple[int, dict[str, Any]]:
    """`update_phase_switching`'s envelope: the shared one without `config`, with the webhook dashboard's
    `phase_switching` block re-read now (`null` while the setting is not offered for this charger)."""
    block = serialize_phase_switching(capture_phase_switching(hass, entry), can_act=True)
    body = {
        "api_version": ENTITY_CONFIG_API_VERSION,
        "ok": code is None,
        "error": code,
        "field_errors": [error.as_dict() for error in field_errors or []],
        "phase_switching": block,
    }
    return _webhook_status(code), body


async def async_webhook_update_phase_switching(
    hass: HomeAssistant, entry: ConfigEntry, payload: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """`update_phase_switching` over the webhook: `{"enabled", "expected"}`, both booleans, where `expected` is
    the value the caller last saw (a mismatch is `spotnav_conflict` and nothing is written). Validated and
    written by `async_update_entity_config`'s own core for the one field `phase_switching`, as
    `async_webhook_update_charger_priority` writes the priority: turning it on where it is not offered is
    `spotnav_invalid_value` with `phase_switching`/`not_writable`, turning it off is always allowed. Returns
    `(http_status, body)`.
    """
    version = payload.get("api_version")
    if version is not None and (isinstance(version, bool) or version != ENTITY_CONFIG_API_VERSION):
        return _phase_switching_answer(hass, entry, ERROR_UNSUPPORTED_VERSION)
    expected = payload.get("expected")
    if not isinstance(expected, bool):
        return _phase_switching_answer(
            hass, entry, ERROR_INVALID_VALUE, [FieldError("expected", ERR_INVALID_VALUE)]
        )
    if "enabled" not in payload:
        return _phase_switching_answer(
            hass, entry, ERROR_INVALID_VALUE, [FieldError(FIELD_PHASE_SWITCHING, ERR_INVALID_VALUE)]
        )
    try:
        await async_update_entity_config(
            hass,
            entry.entry_id,
            scope="charger",
            expected={FIELD_PHASE_SWITCHING: expected},
            changes={FIELD_PHASE_SWITCHING: payload["enabled"]},
        )
    except EntityConfigRefusal as refusal:
        return _phase_switching_answer(hass, entry, refusal.code, refusal.field_errors)
    return _phase_switching_answer(hass, entry, None)


@callback
def async_setup_entity_config_api(hass: HomeAssistant) -> None:
    """Register both commands once for the domain."""
    websocket_api.async_register_command(hass, websocket_get_entity_config)
    websocket_api.async_register_command(hass, websocket_update_entity_config)
    websocket_api.async_register_command(hass, websocket_set_vehicle_soc)
    websocket_api.async_register_command(hass, websocket_update_vehicle)
