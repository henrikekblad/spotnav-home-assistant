"""Pure validation and field-description functions for a charger's and a site's entity choices,
shared by the options flow and the entity-config WebSocket commands (`api/entity_config.py`) so
they cannot validate differently.

Nothing here talks to the websocket layer or writes a config entry; every function reads loaded
Home Assistant state plus config data the caller hands it. `api/entity_config.py` turns a failure
into a wire refusal and a pass into a write.

* Charger fields (`CHARGER_FIELDS`): `charge_control` (`switch`, required), `current_limit`
  (`number`) and `energy_register_entity` (`sensor`). Their only server-side check is the
  cross-entry duplicate-target guard in `vehicles/entity_conflicts.py`. `vehicle_soc` is reported
  read-only: it is resolved system-wide per device (`vehicles/vehicle_discovery.py`), not stored in
  the charger's entry, so `update_entity_config` always refuses a write to it. `phase_switching` (a flag,
  `CONF_PHASE_SWITCHING`: switch the charge to one phase when the sun does not carry three) is listed only
  for a charger it can work on (`phase_switching_offered`); turning it on anywhere else is `not_writable`,
  turning it off is always allowed.
* Site fields (`SITE_FIELDS`): main fuse (A), measurement mode (`direct|derived`), the per-phase
  meters each mode needs, on L1 alone for a single-phase supply or on all three phases (`direct_L{n}`, or per
  phase in derived mode the required
  `derived_L{n}_{power,voltage}` (a phase with its own `_current` may leave the voltage empty: the site's
  nominal voltage stands in) and the optional `_power_export` (the export half of an import/export
  pair), `_reactive_power`, `_apparent_power` and `_current`; without the last three the fuse check
  estimates the current from power), the meter's total grid power (`grid_power_source_power` and the
  optional `grid_power_source_power_export`, the export half of an import/export pair; it is what
  solar and hybrid read on a direct site), the sign options (`site_current_signed`, `grid_power_inverted`,
  `battery_power_inverted`), the battery aggregate power sensor with its optional discharge half, and
  the maximum measurement age. `apply_detection` (write only) applies a detected meter or battery
  (`site/site_detection.py`), or a member charger's own current sensors for its wiring
  (`site/charger_current_offer.py`), chosen by id; the server recomputes the detection and never takes a mapping
  from the caller. The generic current source (`CONF_SITE_CURRENT_SOURCE`, set by a detection or the
  wizard) is not a field: `measurement.current_source` reports it read-only, and naming the three
  `direct_L{n}` entities replaces it. Not included: membership, active control's
  opt-in and the regulator/yield/solar/hybrid settings (`api/site_settings.py`). Numeric bounds
  (`MAIN_FUSE_MIN_A`, `MAX_AGE_MIN_S`) are shared with the flow's schema. Entity existence and
  domain are checked here only; the interactive flow leaves that to its picker.
"""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable, Mapping
import math
from typing import Any, Final, Literal

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from ..const import (
    CONF_MEASURED_CURRENT_SOURCE,
    CONF_PHASE_WIRING,
    CONF_BATTERY_AGGREGATE_POWER_ENTITY,
    CONF_BATTERY_DISCHARGE_POWER_ENTITY,
    CONF_HEAT_METER_ENTITY,
    CONF_BATTERY_POWER_INVERTED,
    CHARGER_PRIORITIES,
    CONF_CHARGE_CONTROL,
    CONF_CHARGER_PRIORITY,
    CONF_CHARGER_PLATFORM,
    CONF_CONTROL_PATH,
    CONF_CURRENT_CONTROL,
    CONF_CURRENT_LIMIT,
    CONF_CURRENT_LIMIT_NONE,
    CONF_ENERGY_REGISTER_NONE,
    CONF_DERIVED_ENTITIES,
    CONF_DIRECT_ENTITIES,
    CONF_ENERGY_REGISTER_ENTITY,
    CONF_POWER_ENTITY,
    CONF_GRID_POWER_INVERTED,
    CONF_GRID_POWER_SOURCE,
    CONF_MAIN_FUSE_A,
    CONF_MAX_AGE_S,
    CONF_MEASUREMENT_MODE,
    CONF_SITE_CURRENT_SIGNED,
    CONF_SITE_CURRENT_SOURCE,
    CONF_MODE,
    CONF_PHASE_SWITCHING,
    CURRENT_CONTROL_NUMBER,
    CURRENT_CONTROL_POWER,
    DEFAULT_CHARGER_PRIORITY,
    DEFAULT_MAX_AGE_S,
    DOMAIN,
    MEASUREMENT_MODE_DERIVED,
    MEASUREMENT_MODE_DIRECT,
    VOLTAGE_BETWEEN_PHASES_CHOICES,
    MODE_DETECTED,
)
from ..planning.first_run import charger_phases_from_entry, site_for_charger
from ..site.priority_store import charger_priority_value
from ..planning.phases import charger_wiring, dc_charger, DEFAULT_WIRING_PHASES
from ..core.electric import site_phase_count, stored_safety_margin_a
from ..planning.grid_voltage import stored_voltage_between_phases_v
from ..runtime import controller_for, site_controller_for
from ..site.heat_meter import needs_setting
from ..site.import_target import stored_import_target_kw
from ..site.inverter_meter import ERROR_INVERTER_SENSOR, inverter_fields
from ..site.battery_limit import battery_import_limit, WARNING_CODE as BATTERY_LIMIT_WARNING
from ..site.site_detection import (
    apply_meter_candidate,
    BatteryCandidate,
    find_own_load_balancing_from_hass,
    freshness_warnings,
    MeterCandidate,
    site_detection,
)
from ..site.charger_current_offer import (
    charger_own_current_sensors,
    ChargerCurrentOffer,
    charger_current_offers,
    OFFER_PREFIX as CHARGER_CURRENT_OFFER_PREFIX,
)
from ..site.measurement_source import PhaseMeasurementSource, grid_power_source_from_dict, source_from_dict
from ..site.solar_capability import solar_capability
from ..execution.charger_entities import (
    charger_entries,
    CONFLICT_DISABLED,
    CONFLICT_GRID_SHARE,
    CONFLICT_OWN_MODE,
    control_path_for_entity,
    disabled_switches,
    own_mode_conflicts,
    own_solar_grid_share,
)
from ..execution.chargers.registry import external_balancer
from ..execution.charger_profiles import PATH_EASEE, profile_for
from ..execution.other_controllers import other_controllers
from ..vehicles.duplicate_chargers import (
    candidate_identity,
    DUPLICATE_CHARGER_ERROR,
    duplicates_of,
    find_duplicate,
    identity_of_entry,
)
from ..vehicles.entity_conflicts import conflict_errors
from ..vehicles.vehicle_discovery import discover_vehicles, soc_choices, vehicle_soc_entity_id


Scope = Literal["charger", "site"]

#: The three phases every per-phase field is named after, in display order.
PHASES: Final = ("L1", "L2", "L3")
#: The readings derived mode takes per phase: `power` (signed, or the import half of a pair) and
#: `voltage` are required; the rest are optional and only sharpen the fuse check.
DERIVED_SUBFIELDS: Final = ("power", "voltage", "power_export", "reactive_power", "apparent_power", "current")
DERIVED_REQUIRED_SUBFIELDS: Final = ("power", "voltage")

FIELD_CHARGE_CONTROL: Final = "charge_control"
FIELD_CURRENT_LIMIT: Final = "current_limit"
FIELD_ENERGY_REGISTER: Final = "energy_register_entity"
FIELD_POWER_ENTITY: Final = "power_entity"
#: The value `current_limit` takes for "SpotNav sets no current and looks nothing up" (`CONF_CURRENT_LIMIT_NONE`),
#: and `energy_register_entity` for "no energy register, and none looked up or detected" (`CONF_ENERGY_REGISTER_NONE`).
#: An entity id always has a dot, so it cannot be mistaken for one.
CURRENT_LIMIT_NONE: Final = "none"
#: Read-only here; see the module docstring.
FIELD_VEHICLE_SOC: Final = "vehicle_soc"
#: The voltage between phases, as the text of the whole number ("400" TN, "230" IT). A site field, and
#: the field of a charger that is in no site (a charger in a site takes its site's).
FIELD_VOLTAGE_BETWEEN_PHASES: Final = "voltage_between_phases_v"
#: How many phases the charger is wired for, as "1" or "3". A charger-scope field only for a charger in no
#: site (a charger in a site takes its wiring from the site's per-charger phase wiring).
FIELD_CHARGER_PHASES: Final = "charger_phases"
CHARGER_PHASES_CHOICES: Final = ("1", "3")
VOLTAGE_CHOICES: Final = tuple(str(volts) for volts in VOLTAGE_BETWEEN_PHASES_CHOICES)
#: The charger's place in its site's allocation order: "first", "normal" (default) or "last". Only a
#: charger in a site has one.
FIELD_CHARGER_PRIORITY: Final = "charger_priority"
#: Where the site reads the charger's own measured current from (the entity, or the three entities,
#: as text; `None` when it reads none). A site's per-charger wiring holds it: stated read-only.
FIELD_CHARGER_MEASURED_SOURCE: Final = "measured_current_source"
#: Phase switching for solar (`CONF_PHASE_SWITCHING`, a flag, off unless set): listed only where it can work
#: (`phase_switching_offered`).
FIELD_PHASE_SWITCHING: Final = "phase_switching"
CHARGER_FIELDS: Final = (
    FIELD_CHARGE_CONTROL,
    FIELD_CURRENT_LIMIT,
    FIELD_ENERGY_REGISTER,
    FIELD_POWER_ENTITY,
    FIELD_VOLTAGE_BETWEEN_PHASES,
    FIELD_CHARGER_PHASES,
    FIELD_CHARGER_PRIORITY,
    FIELD_CHARGER_MEASURED_SOURCE,
    FIELD_PHASE_SWITCHING,
    FIELD_VEHICLE_SOC,
)
FIELD_MAIN_FUSE_A: Final = "main_fuse_a"
FIELD_SAFETY_MARGIN_A: Final = "safety_margin_a"
#: The site's import target in kW (`CONF_IMPORT_TARGET_KW`): optional, `null` (or `""` in a write) is none.
FIELD_IMPORT_TARGET_KW: Final = "import_target_kw"
FIELD_MEASUREMENT_MODE: Final = "measurement_mode"
FIELD_MAX_AGE_S: Final = "max_age_s"
FIELD_BATTERY_AGGREGATE_POWER: Final = "battery_aggregate_power_entity"
FIELD_BATTERY_DISCHARGE_POWER: Final = "battery_discharge_power_entity"
#: The heat pump's electricity meter (`CONF_HEAT_METER_ENTITY`, a power or energy sensor; `""` is none): listed only
#: while SpotNav finds none, or more than one, by itself (`site/heat_meter.py`), or once one is set.
FIELD_HEAT_METER: Final = "heat_meter_entity"
#: The meter's total grid power (`CONF_GRID_POWER_SOURCE`): one signed entity, or with the second field
#: an import/export pair (import minus export). Solar and hybrid read it on a direct site.
FIELD_GRID_POWER_SOURCE_POWER: Final = "grid_power_source_power"
FIELD_GRID_POWER_SOURCE_EXPORT: Final = "grid_power_source_power_export"
GRID_POWER_SOURCE_FIELDS: Final = (FIELD_GRID_POWER_SOURCE_POWER, FIELD_GRID_POWER_SOURCE_EXPORT)
FIELD_SITE_CURRENT_SIGNED: Final = "site_current_signed"
FIELD_GRID_POWER_INVERTED: Final = "grid_power_inverted"
FIELD_BATTERY_POWER_INVERTED: Final = "battery_power_inverted"
#: Write only: a detected meter's or battery's id, applied by the server.
FIELD_APPLY_DETECTION: Final = "apply_detection"
#: Boolean site options and the config key each one is stored under.
FLAG_FIELDS: Final = {
    FIELD_SITE_CURRENT_SIGNED: CONF_SITE_CURRENT_SIGNED,
    FIELD_GRID_POWER_INVERTED: CONF_GRID_POWER_INVERTED,
    FIELD_BATTERY_POWER_INVERTED: CONF_BATTERY_POWER_INVERTED,
}


def direct_field(phase: str) -> str:
    """The `changes`/`fields` key for one direct-mode phase's current sensor."""
    return f"direct_{phase}"


def derived_field(phase: str, sub: str) -> str:
    """The `changes`/`fields` key for one derived-mode phase's power/reactive_power/voltage
    sensor."""
    return f"derived_{phase}_{sub}"


def site_fixed_fields() -> tuple[str, ...]:
    """Every site field name that is not phase-shaped -- always present, whatever the mode."""
    return (
        FIELD_MAIN_FUSE_A,
        FIELD_SAFETY_MARGIN_A,
        FIELD_IMPORT_TARGET_KW,
        FIELD_MEASUREMENT_MODE,
        FIELD_VOLTAGE_BETWEEN_PHASES,
        FIELD_MAX_AGE_S,
        FIELD_BATTERY_AGGREGATE_POWER,
        FIELD_BATTERY_DISCHARGE_POWER,
        *GRID_POWER_SOURCE_FIELDS,
        *FLAG_FIELDS,
        FIELD_HEAT_METER,
        FIELD_APPLY_DETECTION,
    )


def direct_fields() -> tuple[str, ...]:
    return tuple(direct_field(phase) for phase in PHASES)


def derived_fields() -> tuple[str, ...]:
    return tuple(derived_field(phase, sub) for phase in PHASES for sub in DERIVED_SUBFIELDS)


def _voltage_stands_in(field: str, value_of: Callable[[str], Any]) -> bool:
    """Whether `field`, a derived phase's voltage, may stay empty: the phase has its own current, so the
    site's nominal voltage stands in (a delta meter has no phase voltage; `DerivedPhaseInput`). A phase
    with power alone still needs a voltage, and so does one with only apparent or reactive power."""
    for phase in PHASES:
        if field == derived_field(phase, "voltage"):
            return bool(value_of(derived_field(phase, "current")))
    return False


def required_derived_fields() -> tuple[str, ...]:
    return tuple(derived_field(phase, sub) for phase in PHASES for sub in DERIVED_REQUIRED_SUBFIELDS)


#: Optional per-phase fields: clearing one is allowed.
_OPTIONAL_PHASE_FIELDS: Final = frozenset(
    derived_field(phase, sub) for phase in PHASES for sub in DERIVED_SUBFIELDS if sub not in DERIVED_REQUIRED_SUBFIELDS
)
#: The phases a single-phase supply does not have: their meters may stay empty, both of them
#: (`core.electric.site_phase_count`), and a site is measured on L1 alone or on all three.
_OTHER_PHASES: Final = ("L2", "L3")
#: The meter fields of L2 and L3 that are required on a three-phase site and empty on a single-phase one.
_OTHER_PHASE_FIELDS: Final = frozenset(
    [direct_field(phase) for phase in _OTHER_PHASES]
    + [derived_field(phase, sub) for phase in _OTHER_PHASES for sub in DERIVED_REQUIRED_SUBFIELDS]
)


def _phase_measured(mode: str, phase: str, value_of: Callable[[str], Any]) -> bool:
    """Whether a phase is given a meter: its current in direct mode, any of its sensors in derived mode."""
    if mode == MEASUREMENT_MODE_DIRECT:
        return bool(value_of(direct_field(phase)))
    return any(value_of(derived_field(phase, sub)) for sub in DERIVED_SUBFIELDS)


def _measured_phases(mode: str, value_of: Callable[[str], Any]) -> tuple[str, ...]:
    """The phases a site's meter fields name: L1 alone (a single-phase supply) when neither L2 nor L3 is given its
    meter, else all three (any one left empty is then missing)."""
    if any(_phase_measured(mode, phase, value_of) for phase in _OTHER_PHASES):
        return PHASES
    return ("L1",)


# Shared with the flow's `vol.Range` on these two fields so the numbers cannot drift.
MAIN_FUSE_MIN_A: Final = 0.1
#: The flow allows a margin of zero; it must stay below the main fuse (`flows/site_form.site_margin_errors`).
SAFETY_MARGIN_MIN_A: Final = 0.0
MAX_AGE_MIN_S: Final = 1.0
#: An import target's bounds (kW): above nothing a household imports, below what a main fuse could carry.
IMPORT_TARGET_MIN_KW: Final = 0.1
IMPORT_TARGET_MAX_KW: Final = 1000.0

# Stable per-field codes, looked up by the card, never shown as prose.
ERR_REQUIRED: Final = "required"
ERR_ENTITY_NOT_FOUND: Final = "entity_not_found"
ERR_WRONG_DOMAIN: Final = "wrong_domain"
ERR_INVALID_VALUE: Final = "invalid_value"
ERR_NOT_WRITABLE: Final = "not_writable"
#: A detected charger's new charge control cannot be told how to start and stop (see
#: `execution/charger_entities.control_path_for_entity`).
ERR_CONTROL_PATH_UNKNOWN: Final = "control_path_unknown"
ERR_UNKNOWN_FIELD: Final = "unknown_field"
ERR_UNKNOWN_VEHICLE: Final = "unknown_vehicle"
ERR_DUPLICATE_CHARGER: Final = DUPLICATE_CHARGER_ERROR
#: A site meter field given an inverter's own phase sensor, which never sees the house's loads (`site/inverter_meter.py`).
ERR_INVERTER_SENSOR: Final = ERROR_INVERTER_SENSOR
#: A charger field given one of SpotNav's own entities (its charge current number, its session energy sensor): what
#: SpotNav writes or counts itself is never the charger's control or reading (`own_entity_errors`).
ERR_OWN_ENTITY: Final = "spotnav_own_entity"
#: `control.conflicts` kind for another entry that is the same physical charger.
CONFLICT_DUPLICATE: Final = "duplicate_charger"
CONFLICT_OTHER_CONTROLLER: Final = "other_controller"

_ENTITY_DOMAIN: Final[dict[str, str]] = {
    FIELD_CHARGE_CONTROL: "switch",
    FIELD_CURRENT_LIMIT: "number",
    FIELD_ENERGY_REGISTER: "sensor",
    FIELD_POWER_ENTITY: "sensor",
    FIELD_VEHICLE_SOC: "sensor",
    FIELD_BATTERY_AGGREGATE_POWER: "sensor",
    FIELD_BATTERY_DISCHARGE_POWER: "sensor",
    FIELD_HEAT_METER: "sensor",
    FIELD_GRID_POWER_SOURCE_POWER: "sensor",
    FIELD_GRID_POWER_SOURCE_EXPORT: "sensor",
}
for _phase in PHASES:
    _ENTITY_DOMAIN[direct_field(_phase)] = "sensor"
    for _sub in DERIVED_SUBFIELDS:
        _ENTITY_DOMAIN[derived_field(_phase, _sub)] = "sensor"
del _phase, _sub

#: Device classes offered to the picker; metadata only, not re-checked on submission.
_ENTITY_DEVICE_CLASSES: Final[dict[str, tuple[str, ...]]] = {
    FIELD_CHARGE_CONTROL: (),
    FIELD_CURRENT_LIMIT: (),
    FIELD_ENERGY_REGISTER: ("energy",),
    FIELD_POWER_ENTITY: ("power",),
    FIELD_VEHICLE_SOC: ("battery",),
    FIELD_BATTERY_AGGREGATE_POWER: ("power",),
    FIELD_BATTERY_DISCHARGE_POWER: ("power",),
    FIELD_HEAT_METER: ("power", "energy"),
    FIELD_GRID_POWER_SOURCE_POWER: ("power",),
    FIELD_GRID_POWER_SOURCE_EXPORT: ("power",),
}
for _phase in PHASES:
    _ENTITY_DEVICE_CLASSES[direct_field(_phase)] = ("current",)
    _ENTITY_DEVICE_CLASSES[derived_field(_phase, "power")] = ("power",)
    _ENTITY_DEVICE_CLASSES[derived_field(_phase, "power_export")] = ("power",)
    _ENTITY_DEVICE_CLASSES[derived_field(_phase, "reactive_power")] = ("reactive_power",)
    _ENTITY_DEVICE_CLASSES[derived_field(_phase, "apparent_power")] = ("apparent_power",)
    _ENTITY_DEVICE_CLASSES[derived_field(_phase, "current")] = ("current",)
    _ENTITY_DEVICE_CLASSES[derived_field(_phase, "voltage")] = ("voltage",)
del _phase


@dataclass(frozen=True, slots=True)
class FieldError:
    """One field's refusal: a stable code, never prose."""

    field: str
    code: str

    def as_dict(self) -> dict[str, str]:
        return {"field": self.field, "code": self.code}


#: A detected charger's charge control may be a select, a button or (Easee) the status sensor that
#: identifies it; every other charger's is a switch.
DETECTED_CHARGE_CONTROL_DOMAINS: Final = ("switch", "select", "button", "sensor")


def charge_control_is_fixed(entry: ConfigEntry) -> bool:
    """Whether the charger's start and stop is not an entity at all: Easee is paused and resumed
    through its own `action_command` service, and the entity stored as `charge_control` (its status
    sensor) only identifies the charger. Choosing another entity there could never change how it is
    started, so the field is read-only for it.
    """
    path = entry.data.get(CONF_CONTROL_PATH)
    return (
        entry.data.get(CONF_MODE) == MODE_DETECTED and isinstance(path, dict) and path.get("kind") == PATH_EASEE
    )


def _charge_control_domains(entry: ConfigEntry) -> tuple[str, ...]:
    if entry.data.get(CONF_MODE) == MODE_DETECTED:
        return DETECTED_CHARGE_CONTROL_DOMAINS
    return (_ENTITY_DOMAIN[FIELD_CHARGE_CONTROL],)


def _entity_ref(
    hass: HomeAssistant,
    field: str,
    entity_id: Any,
    domains: tuple[str, ...] | None = None,
) -> tuple[tuple[str, str] | None, FieldError | None]:
    """`((entity_id, friendly_name), None)` for a submitted value that exists, is enabled and has the
    required domain, or `(None, FieldError)`. Device class and unit are not checked.
    """
    if not isinstance(entity_id, str) or not entity_id:
        return None, FieldError(field, ERR_ENTITY_NOT_FOUND)
    registry_entry = er.async_get(hass).async_get(entity_id)
    if registry_entry is None:
        return None, FieldError(field, ERR_ENTITY_NOT_FOUND)
    if registry_entry.domain not in (domains or (_ENTITY_DOMAIN[field],)):
        return None, FieldError(field, ERR_WRONG_DOMAIN)
    state = hass.states.get(entity_id)
    friendly_name = state.name if state is not None else entity_id
    return (entity_id, friendly_name), None


def _current_entity_value(hass: HomeAssistant, entity_id: str | None) -> dict[str, Any] | None:
    """The `{"entity_id", "friendly_name", "exists"}` object `get_entity_config` reports for a stored
    entity id, or `None` for "nothing configured".

    A stored id that no longer resolves reports itself with `exists: false`. An entity that is merely
    unavailable (it has a state or is registered) still counts as existing.
    """
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    registered = er.async_get(hass).async_get(entity_id) is not None
    return {
        "entity_id": entity_id,
        "friendly_name": state.name if state is not None else entity_id,
        "exists": state is not None or registered,
    }


SOURCE_CONFIGURED: Final = "configured"
SOURCE_AUTOMATIC: Final = "automatic"


def _effective_value(hass: HomeAssistant, entity_id: str | None, source: str) -> dict[str, str] | None:
    """`get_entity_config`'s `effective` object: the entity actually read, its friendly name and where
    the choice came from, or `None`.
    """
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    return {
        "entity_id": entity_id,
        "friendly_name": state.name if state is not None else entity_id,
        "source": source,
    }


def _entity_exists(hass: HomeAssistant, entity_id: str) -> bool:
    return hass.states.get(entity_id) is not None or er.async_get(hass).async_get(entity_id) is not None


def _charger_effective(hass: HomeAssistant, entry: ConfigEntry, values: dict[str, str]) -> dict[str, dict[str, str] | None]:
    """The entity each charger field really resolves to, asked of the loaded controller
    (`ChargingController.energy_register_entity_id`, `.ocpp_controls`). Read-only.

    * `current_limit`: the configured entity while it exists, else the OCPP 0.12 session limit.
    * `energy_register_entity`: the configured one, else the controller's auto-resolved register; none for a
      smart plug, whose energy comes from its power entity.
    """
    controller = controller_for(hass, entry.entry_id)
    effective: dict[str, dict[str, str] | None] = {
        FIELD_CHARGE_CONTROL: _effective_value(hass, values[FIELD_CHARGE_CONTROL], SOURCE_CONFIGURED),
    }

    limit = values[FIELD_CURRENT_LIMIT]
    if limit == CURRENT_LIMIT_NONE:
        # Chosen: nothing is read and nothing is looked up.
        effective[FIELD_CURRENT_LIMIT] = None
    elif limit and _entity_exists(hass, limit):
        effective[FIELD_CURRENT_LIMIT] = _effective_value(hass, limit, SOURCE_CONFIGURED)
    else:
        controls = getattr(controller, "ocpp_controls", None)
        effective[FIELD_CURRENT_LIMIT] = _effective_value(
            hass, getattr(controls, "session_limit_entity", None), SOURCE_AUTOMATIC
        )

    register = values[FIELD_ENERGY_REGISTER]
    power = values[FIELD_POWER_ENTITY]
    if register == CURRENT_LIMIT_NONE:
        # Chosen: nothing is read and nothing is looked up.
        effective[FIELD_ENERGY_REGISTER] = None
    elif power and not register:
        # A smart plug's energy comes from its power: the register the controller resolves is SpotNav's own
        # sensor integrating that power, not a meter found automatically.
        effective[FIELD_ENERGY_REGISTER] = None
    elif register:
        effective[FIELD_ENERGY_REGISTER] = _effective_value(hass, register, SOURCE_CONFIGURED)
    else:
        effective[FIELD_ENERGY_REGISTER] = _effective_value(
            hass, getattr(controller, "energy_register_entity_id", None), SOURCE_AUTOMATIC
        )
    effective[FIELD_POWER_ENTITY] = _effective_value(hass, power, SOURCE_CONFIGURED) if power else None
    return effective



def own_entity_errors(hass: HomeAssistant, fields: Mapping[str, str | None]) -> dict[str, str]:
    """`{field: ERR_OWN_ENTITY}` for every field whose entity is one of SpotNav's own (registered by this
    integration): its charge current number as the charger's current limit would be written to itself and never reach
    the charger, and its own energy or power sensor says what SpotNav counted, not what the charger measured."""
    registry = er.async_get(hass)
    errors: dict[str, str] = {}
    for field, entity_id in fields.items():
        entry = registry.async_get(entity_id) if entity_id else None
        if entry is not None and entry.platform == DOMAIN:
            errors[field] = ERR_OWN_ENTITY
    return errors


def validate_charger_entities(
    hass: HomeAssistant,
    *,
    charge_control: str,
    current_limit: str | None,
    exclude_entry_id: str | None = None,
    measured_entities: tuple[str, ...] = (),
    other_entities: Mapping[str, str | None] | None = None,
) -> dict[str, str]:
    """The guards for a charger's entities: none of them one of SpotNav's own (`own_entity_errors`; `other_entities`
    is `{field: entity}` for the energy register, the power and the status sensor a form also asks for), then the
    cross-entry ones: the same charge-control switch or current-limit number (`entity_conflicts.conflict_errors`),
    then the same physical charger through other entities (`duplicate_chargers`, `ERR_DUPLICATE_CHARGER` on the charge
    control).

    Returns `{field: code}` or `{}`.
    """
    own = own_entity_errors(
        hass,
        {FIELD_CHARGE_CONTROL: charge_control, FIELD_CURRENT_LIMIT: current_limit, **(other_entities or {})},
    )
    if own:
        return own
    errors = conflict_errors(
        hass,
        charge_control=charge_control,
        current_limit=current_limit,
        exclude_entry_id=exclude_entry_id,
    )
    if errors:
        return errors
    if duplicate_charger_of(
        hass,
        charge_control=charge_control,
        current_limit=current_limit,
        exclude_entry_id=exclude_entry_id,
        measured_entities=measured_entities,
    ):
        return {FIELD_CHARGE_CONTROL: ERR_DUPLICATE_CHARGER}
    return {}


def duplicate_charger_of(
    hass: HomeAssistant,
    *,
    charge_control: str,
    current_limit: str | None,
    exclude_entry_id: str | None = None,
    measured_entities: tuple[str, ...] = (),
) -> Any:
    """The other charger entry this candidate duplicates (`DuplicateCharger`), or `None`.

    An entry being edited keeps the measured-current entities it already has.
    """
    if exclude_entry_id and not measured_entities:
        edited = hass.config_entries.async_get_entry(exclude_entry_id)
        if edited is not None:
            measured_entities = tuple(sorted(identity_of_entry(hass, edited).measured))
    return find_duplicate(
        hass,
        candidate_identity(
            hass,
            charge_control=charge_control,
            current_limit=current_limit,
            measured=measured_entities,
        ),
        exclude_entry_id=exclude_entry_id,
    )


def duplicate_placeholders(
    hass: HomeAssistant,
    errors: dict[str, str],
    *,
    charge_control: str,
    current_limit: str | None,
    exclude_entry_id: str | None = None,
    measured_entities: tuple[str, ...] = (),
) -> dict[str, str]:
    """The `description_placeholders` a flow form needs when `errors` holds `duplicate_charger`:
    `other` is the title of the entry that is the same charger (empty otherwise).
    """
    if errors.get(FIELD_CHARGE_CONTROL) != ERR_DUPLICATE_CHARGER:
        return {}
    duplicate = duplicate_charger_of(
        hass,
        charge_control=charge_control,
        current_limit=current_limit,
        exclude_entry_id=exclude_entry_id,
        measured_entities=measured_entities,
    )
    return {"other": duplicate.title if duplicate is not None else ""}


def _automatic_current_limit(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, str] | None:
    """The `{entity_id, friendly_name}` the automatic lookup finds for the current limit (the OCPP
    session limit of the charger's connector), or `None`. Independent of any choice made.
    """
    controller = controller_for(hass, entry.entry_id)
    entity_id = getattr(getattr(controller, "ocpp_controls", None), "session_limit_entity", None)
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    return {"entity_id": entity_id, "friendly_name": state.name if state is not None else entity_id}


def _automatic_energy_register(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, str] | None:
    """The `{entity_id, friendly_name}` of the lifetime register detection finds for this charger now
    (`energy_register.detected_register`), or `None`. Independent of any choice made, so a register
    found after "None" was chosen can be chosen again.
    """
    from ..energy_register import detected_register  # noqa: PLC0415 - the flows import this module

    controller = controller_for(hass, entry.entry_id)
    entity_id = detected_register(hass, dict(entry.data), ocpp_target=getattr(controller, "ocpp_target", None))
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    return {"entity_id": entity_id, "friendly_name": state.name if state is not None else entity_id}


def current_limit_none_allowed(entry: ConfigEntry) -> bool:
    """Whether SpotNav can do without a current limit: not while the current is set through that
    number (`CURRENT_CONTROL_NUMBER`), which then is the actuator.
    """
    return entry.data.get(CONF_CURRENT_CONTROL) not in (CURRENT_CONTROL_NUMBER, CURRENT_CONTROL_POWER)


def _voltage_text(entry: ConfigEntry) -> str:
    """The entry's stored voltage between phases as the text a field carries."""
    return str(int(stored_voltage_between_phases_v(entry.data)))


def _voltage_error(changes: dict[str, Any]) -> FieldError | None:
    if FIELD_VOLTAGE_BETWEEN_PHASES not in changes:
        return None
    value = changes[FIELD_VOLTAGE_BETWEEN_PHASES]
    if isinstance(value, bool) or str(value) not in VOLTAGE_CHOICES:
        return FieldError(FIELD_VOLTAGE_BETWEEN_PHASES, ERR_INVALID_VALUE)
    return None


def _voltage_descriptor(scope: Scope, value: str) -> dict[str, Any]:
    return {
        "field": FIELD_VOLTAGE_BETWEEN_PHASES,
        "scope": scope,
        "kind": "enum",
        "required": True,
        "writable": True,
        "value": value,
        "choices": list(VOLTAGE_CHOICES),
    }


def phase_switching_offered(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Whether phase switching for solar is offered for this charger: its integration can switch the phases
    (`adapter.phase_switch`), it is wired for three phases, and its site has a solar source (knows the grid's
    signed power, `site/solar_capability.py`). Anywhere else the setting is not listed."""
    controller = controller_for(hass, entry.entry_id)
    if controller is None or controller.adapter.phase_switch is None:
        return False
    if (charger_wiring(hass, entry.entry_id) or DEFAULT_WIRING_PHASES) != 3:
        return False
    site = site_for_charger(hass, entry.entry_id)
    if site is None:
        return False
    return solar_capability(site.data.get(CONF_MEASUREMENT_MODE), site.data.get(CONF_GRID_POWER_SOURCE)).capable


def current_charger_values(entry: ConfigEntry, hass: HomeAssistant | None = None) -> dict[str, Any]:
    """The writable charger fields' stored values, `""` for "not configured" (as `entry.data`), except
    `current_limit` and `energy_register_entity`, which are `CURRENT_LIMIT_NONE` once the person chose "None",
    and `phase_switching`, a boolean. With `hass`, `charger_priority` is derived from the site's priority list once
    one is stored (`priority_store.charger_priority_value`).
    """
    priority = entry.data.get(CONF_CHARGER_PRIORITY) or DEFAULT_CHARGER_PRIORITY
    site = None if hass is None else site_for_charger(hass, entry.entry_id)
    if hass is not None and site is not None:
        priority = charger_priority_value(hass, site, entry.entry_id)
    return {
        FIELD_CHARGE_CONTROL: entry.data.get(CONF_CHARGE_CONTROL) or "",
        FIELD_CURRENT_LIMIT: (
            CURRENT_LIMIT_NONE
            if entry.data.get(CONF_CURRENT_LIMIT_NONE)
            else entry.data.get(CONF_CURRENT_LIMIT) or ""
        ),
        FIELD_ENERGY_REGISTER: (
            CURRENT_LIMIT_NONE
            if entry.data.get(CONF_ENERGY_REGISTER_NONE)
            else entry.data.get(CONF_ENERGY_REGISTER_ENTITY) or ""
        ),
        FIELD_POWER_ENTITY: entry.data.get(CONF_POWER_ENTITY) or "",
        FIELD_VOLTAGE_BETWEEN_PHASES: _voltage_text(entry),
        FIELD_CHARGER_PHASES: str(charger_phases_from_entry(entry.data) or 3),
        FIELD_CHARGER_PRIORITY: priority,
        FIELD_PHASE_SWITCHING: entry.data.get(CONF_PHASE_SWITCHING) is True,
    }


def charger_field_errors(
    hass: HomeAssistant,
    *,
    entry: ConfigEntry,
    changes: dict[str, Any],
) -> list[FieldError]:
    """Every field error one charger's proposed `changes` produces.

    Each touched field is checked for existence and domain. `charge_control` is required (empty is
    `ERR_REQUIRED`); the other two are optional and a falsy value clears them. Naming `vehicle_soc`
    fails with `ERR_NOT_WRITABLE`. The duplicate guard runs once over the resulting
    charge_control/current_limit pair, only when neither failed its own check.
    """
    errors: list[FieldError] = []
    resolved: dict[str, str] = {}
    for field in (FIELD_CHARGE_CONTROL, FIELD_CURRENT_LIMIT, FIELD_ENERGY_REGISTER, FIELD_POWER_ENTITY):
        if field not in changes:
            continue
        value = changes[field]
        if (
            field == FIELD_CHARGE_CONTROL
            and charge_control_is_fixed(entry)
            and value != current_charger_values(entry)[FIELD_CHARGE_CONTROL]
        ):
            errors.append(FieldError(field, ERR_NOT_WRITABLE))
            continue
        if field == FIELD_ENERGY_REGISTER and value == CURRENT_LIMIT_NONE:
            # Always allowed: a charger without a register only counts less.
            resolved[field] = ""
            continue
        if field == FIELD_CURRENT_LIMIT and value == CURRENT_LIMIT_NONE:
            if current_limit_none_allowed(entry) or current_charger_values(entry)[field] == CURRENT_LIMIT_NONE:
                resolved[field] = ""
            else:
                errors.append(FieldError(field, ERR_INVALID_VALUE))
            continue
        if not value:
            if field == FIELD_CHARGE_CONTROL:
                errors.append(FieldError(field, ERR_REQUIRED))
            else:
                resolved[field] = ""
            continue
        ref, error = _entity_ref(
            hass,
            field,
            value,
            _charge_control_domains(entry) if field == FIELD_CHARGE_CONTROL else None,
        )
        if error is not None:
            errors.append(error)
        else:
            resolved[field] = ref[0]

    for field in own_entity_errors(hass, resolved):
        # One of SpotNav's own entities is never the charger's control or reading.
        errors.append(FieldError(field, ERR_OWN_ENTITY))
        del resolved[field]

    if FIELD_VEHICLE_SOC in changes:
        errors.append(FieldError(FIELD_VEHICLE_SOC, ERR_NOT_WRITABLE))

    if FIELD_CHARGER_MEASURED_SOURCE in changes:
        # Held by the site's wiring, set in the site's own settings.
        errors.append(FieldError(FIELD_CHARGER_MEASURED_SOURCE, ERR_NOT_WRITABLE))

    if FIELD_VOLTAGE_BETWEEN_PHASES in changes:
        if site_for_charger(hass, entry.entry_id) is not None:
            # The site holds it for its chargers.
            errors.append(FieldError(FIELD_VOLTAGE_BETWEEN_PHASES, ERR_NOT_WRITABLE))
        elif (error := _voltage_error(changes)) is not None:
            errors.append(error)

    if FIELD_CHARGER_PHASES in changes:
        if site_for_charger(hass, entry.entry_id) is not None:
            # The site's phase wiring holds it for its chargers.
            errors.append(FieldError(FIELD_CHARGER_PHASES, ERR_NOT_WRITABLE))
        elif isinstance(changes[FIELD_CHARGER_PHASES], bool) or str(changes[FIELD_CHARGER_PHASES]) not in CHARGER_PHASES_CHOICES:
            errors.append(FieldError(FIELD_CHARGER_PHASES, ERR_INVALID_VALUE))
        elif str(changes[FIELD_CHARGER_PHASES]) == "1" and dc_charger(hass, entry.entry_id):
            # A DC charger is driven only on three phases (`execution/chargers/sigenergy.py`).
            errors.append(FieldError(FIELD_CHARGER_PHASES, ERR_INVALID_VALUE))

    if FIELD_CHARGER_PRIORITY in changes:
        if site_for_charger(hass, entry.entry_id) is None:
            # Only a site has an order to take a place in.
            errors.append(FieldError(FIELD_CHARGER_PRIORITY, ERR_NOT_WRITABLE))
        elif changes[FIELD_CHARGER_PRIORITY] not in CHARGER_PRIORITIES:
            errors.append(FieldError(FIELD_CHARGER_PRIORITY, ERR_INVALID_VALUE))

    if FIELD_PHASE_SWITCHING in changes:
        if not isinstance(changes[FIELD_PHASE_SWITCHING], bool):
            errors.append(FieldError(FIELD_PHASE_SWITCHING, ERR_INVALID_VALUE))
        elif changes[FIELD_PHASE_SWITCHING] and not phase_switching_offered(hass, entry):
            # Off is always allowed (a setting left on where it no longer works can be cleared).
            errors.append(FieldError(FIELD_PHASE_SWITCHING, ERR_NOT_WRITABLE))

    if (
        FIELD_CHARGE_CONTROL in resolved
        and entry.data.get(CONF_MODE) == MODE_DETECTED
        and detected_control_path(hass, entry, resolved[FIELD_CHARGE_CONTROL]) is None
    ):
        # The entity exists but nothing says how to start a charge with it.
        errors.append(FieldError(FIELD_CHARGE_CONTROL, ERR_CONTROL_PATH_UNKNOWN))

    failed_fields = {error.field for error in errors}
    if (FIELD_CHARGE_CONTROL in changes or FIELD_CURRENT_LIMIT in changes) and not (
        FIELD_CHARGE_CONTROL in failed_fields or FIELD_CURRENT_LIMIT in failed_fields
    ):
        current = current_charger_values(entry, hass)
        charge_control = resolved.get(FIELD_CHARGE_CONTROL, current[FIELD_CHARGE_CONTROL])
        current_limit = resolved.get(FIELD_CURRENT_LIMIT, current[FIELD_CURRENT_LIMIT])
        current_limit = None if current_limit in ("", CURRENT_LIMIT_NONE) else current_limit
        conflicts = validate_charger_entities(
            hass,
            charge_control=charge_control,
            current_limit=current_limit,
            exclude_entry_id=entry.entry_id,
        )
        errors.extend(FieldError(field, code) for field, code in conflicts.items())
    return errors


def charger_field_descriptors(hass: HomeAssistant, entry: ConfigEntry) -> list[dict[str, Any]]:
    """`get_entity_config`'s `fields` entries for one charger, all scoped `"charger"`: `charge_control`,
    `current_limit`, `energy_register_entity`, `vehicle_soc`, and `phase_switching` only where it is offered.
    """
    values = current_charger_values(entry, hass)
    effective = _charger_effective(hass, entry, values)
    return [
        _entity_field_descriptor(
            hass,
            field=FIELD_CHARGE_CONTROL,
            scope="charger",
            required=True,
            writable=not charge_control_is_fixed(entry),
            current_entity_id=values[FIELD_CHARGE_CONTROL] or None,
            effective=effective[FIELD_CHARGE_CONTROL],
            domains=_charge_control_domains(entry),
        ),
        _entity_field_descriptor(
            hass,
            field=FIELD_CURRENT_LIMIT,
            scope="charger",
            required=False,
            writable=True,
            current_entity_id=None if values[FIELD_CURRENT_LIMIT] == CURRENT_LIMIT_NONE else values[FIELD_CURRENT_LIMIT] or None,
            effective=effective[FIELD_CURRENT_LIMIT],
            none_choice={
                "allowed": current_limit_none_allowed(entry),
                "chosen": values[FIELD_CURRENT_LIMIT] == CURRENT_LIMIT_NONE,
                # What automatic would find, also while "None" is chosen, so it can be chosen again.
                "automatic": _automatic_current_limit(hass, entry),
            },
        ),
        _entity_field_descriptor(
            hass,
            field=FIELD_ENERGY_REGISTER,
            scope="charger",
            required=False,
            writable=True,
            current_entity_id=None if values[FIELD_ENERGY_REGISTER] == CURRENT_LIMIT_NONE else values[FIELD_ENERGY_REGISTER] or None,
            effective=effective[FIELD_ENERGY_REGISTER],
            none_choice={
                "allowed": True,
                "chosen": values[FIELD_ENERGY_REGISTER] == CURRENT_LIMIT_NONE,
                # What detection finds, also while "None" is chosen, so it can be chosen again.
                "automatic": _automatic_energy_register(hass, entry),
            },
        ),
        _entity_field_descriptor(
            hass,
            field=FIELD_POWER_ENTITY,
            scope="charger",
            required=False,
            writable=True,
            current_entity_id=values[FIELD_POWER_ENTITY] or None,
            effective=effective[FIELD_POWER_ENTITY],
        ),
        *(
            [
                _voltage_descriptor("charger", values[FIELD_VOLTAGE_BETWEEN_PHASES]),
                {
                    "field": FIELD_CHARGER_PHASES,
                    "scope": "charger",
                    "kind": "enum",
                    "required": True,
                    "writable": True,
                    "value": values[FIELD_CHARGER_PHASES],
                    "choices": list(CHARGER_PHASES_CHOICES),
                },
            ]
            if site_for_charger(hass, entry.entry_id) is None
            else [
                # The site holds the wiring of its chargers: stated here read-only, for the card to word.
                {
                    "field": FIELD_CHARGER_PHASES,
                    "scope": "charger",
                    "kind": "enum",
                    "required": True,
                    "writable": False,
                    "value": str(charger_wiring(hass, entry.entry_id) or DEFAULT_WIRING_PHASES),
                    "choices": list(CHARGER_PHASES_CHOICES),
                }
            ]
        ),
        *(
            [
                {
                    "field": FIELD_CHARGER_PRIORITY,
                    "scope": "charger",
                    "kind": "enum",
                    "required": True,
                    "writable": True,
                    "value": values[FIELD_CHARGER_PRIORITY],
                    "choices": list(CHARGER_PRIORITIES),
                }
            ]
            if site_for_charger(hass, entry.entry_id) is not None
            else []
        ),
        *(
            [
                {
                    "field": FIELD_CHARGER_MEASURED_SOURCE,
                    "scope": "charger",
                    "kind": "enum",
                    "required": False,
                    "writable": False,
                    "value": _measured_source_text(hass, entry.entry_id),
                    "choices": [],
                    # The charger's own sensors its integration offers for it, so the card can name them
                    # while the wiring has none (`site/charger_current_offer.py`); `None` otherwise.
                    "own_sensors": _own_sensors_row(hass, entry.entry_id),
                }
            ]
            if site_for_charger(hass, entry.entry_id) is not None
            else []
        ),
        *(
            [
                {
                    "field": FIELD_PHASE_SWITCHING,
                    "scope": "charger",
                    "kind": "flag",
                    "required": False,
                    "writable": True,
                    "value": bool(values[FIELD_PHASE_SWITCHING]),
                }
            ]
            if phase_switching_offered(hass, entry)
            else []
        ),
        vehicle_soc_descriptor(hass),
    ]


def _own_sensors_row(hass: HomeAssistant, charger_entry_id: str) -> dict[str, str] | None:
    """`{integration, sensors}`: the charger's own current sensors, named for a sentence, while its site's
    wiring reads none; `None` when it reads one or the charger's profile names none."""
    if _measured_source_text(hass, charger_entry_id) is not None:
        return None
    sensors = charger_own_current_sensors(hass, charger_entry_id)
    return None if sensors is None else {"integration": sensors.integration, "sensors": sensors.sensors_text}


def _measured_source_text(hass: HomeAssistant, charger_entry_id: str) -> str | None:
    """The entity the site reads this charger's measured current from: its id, or the three ids of a
    per-phase source joined by commas; `None` when the site's wiring has none."""
    site = site_for_charger(hass, charger_entry_id)
    wiring = ((site.data.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}) if site is not None else {}
    source = source_from_dict(wiring.get(CONF_MEASURED_CURRENT_SOURCE))
    if source is None:
        return None
    if source.kind in ("attributes", "power"):
        return source.entity_id
    return ", ".join((source.entity_ids or {})[phase] for phase in PHASES if phase in (source.entity_ids or {}))


def detected_control_path(hass: HomeAssistant, entry: ConfigEntry, charge_control: str) -> dict[str, Any] | None:
    """The control path a detected charger gets when its charge control is `charge_control`: the
    stored one while the entity is unchanged, else what the new entity's domain and options mean, or
    `None` when nothing can be told (the edit is then refused).
    """
    stored = entry.data.get(CONF_CONTROL_PATH)
    return control_path_for_entity(
        hass,
        charge_control,
        detected_path=stored if isinstance(stored, dict) else None,
        charge_control_is_identity=charge_control == (entry.data.get(CONF_CHARGE_CONTROL) or ""),
    )


def charger_control_descriptor(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any] | None:
    """`get_entity_config`'s `control` block: how this charger is started, stopped and given a
    current, what it reads its state from, the write policy every current write obeys, what the
    adapter supports now, and which of the charger's own modes are on. `None` while the charger is
    not loaded. Read only: the card shows it, it cannot change it.
    """
    controller = controller_for(hass, entry.entry_id)
    if controller is None:
        return None
    adapter = controller.adapter
    description = adapter.describe()
    profile = profile_for(adapter.platform)
    conflicts: list[dict[str, str]] = []
    if profile is not None:
        entries = charger_entries(hass, controller.charge_control, profile)
        conflicts = [
            {"kind": kind, "entity_id": found.entity_id, "label": found.label, "state": found.state}
            for kind, found in (
                *(
                    (CONFLICT_OWN_MODE, item)
                    for item in own_mode_conflicts(
                        hass, entries, profile, own_solar=controller.own_solar_in_effect
                    )
                ),
                *((CONFLICT_DISABLED, item) for item in disabled_switches(hass, entries, profile)),
            )
        ]
        site = site_for_charger(hass, entry.entry_id)
        if controller.own_solar_in_effect and site is not None and stored_import_target_kw(site.data) is not None:
            # The sun is handed to the charger and the site has an import target: said where the charger's own setting
            # lets that charge take part of its power from the grid (`state` is the share that is surplus, in percent).
            share = own_solar_grid_share(hass, entries, profile)
            if share is not None:
                conflicts.append(
                    {
                        "kind": CONFLICT_GRID_SHARE,
                        "entity_id": share.entity_id,
                        "label": share.label,
                        "state": share.state,
                    }
                )
    registered_control = er.async_get(hass).async_get(controller.charge_control)
    conflicts.extend(
        # Another integration that switches or limits this charger (or any charger): its name in `label`,
        # the charge control it is set against in `entity_id` and its scope in `state`.
        {"kind": CONFLICT_OTHER_CONTROLLER, "entity_id": controller.charge_control, "label": found.name, "state": found.scope}
        for found in other_controllers(
            hass,
            charge_control=controller.charge_control,
            device_id=registered_control.device_id if registered_control is not None else None,
        )
    )
    conflicts.extend(
        # What the two share goes in `label` and its identifier in `entity_id`; `state` names the other.
        {"kind": CONFLICT_DUPLICATE, "entity_id": found.what, "label": found.shared, "state": found.title}
        for found in duplicates_of(hass, entry)
    )
    return {
        "platform": description["platform"],
        "start_stop": description["start_stop"],
        "current": {**description["current"], "enabled": adapter.current_enabled},
        "charging_state": description["charging_state"],
        "policy": description["policy"],
        "capabilities": description["capabilities"],
        "conflicts": conflicts,
    }


def vehicle_soc_descriptor(hass: HomeAssistant) -> dict[str, Any]:
    """`get_entity_config`'s `vehicle_soc` field, system-wide.

    `current`/`effective` report an entity only for a household with exactly one detected vehicle;
    zero or several report "nothing chosen" rather than guess. `writable` stays false; the choice is
    made per vehicle by `spotnav/choose_vehicle_soc`.
    """
    vehicles = discover_vehicles(hass)
    entity_id = vehicle_soc_entity_id(hass, vehicles[0].id) if len(vehicles) == 1 else None
    return _entity_field_descriptor(
        hass,
        field=FIELD_VEHICLE_SOC,
        scope="charger",
        required=False,
        writable=False,
        current_entity_id=entity_id,
        effective=_effective_value(hass, entity_id, SOURCE_AUTOMATIC),
    )


def vehicle_soc_vehicles(hass: HomeAssistant) -> list[dict[str, Any]]:
    """The config block's `vehicles`: one `{id, name, selected, source, candidates}` row per vehicle
    whose state-of-charge sensor may be chosen. `selected` is the entity really used (`None` while
    ambiguous), `source` is `confirmed`, `automatic` or `None`, `candidates` the percent-shaped
    battery sensors.
    """

    def named(entity_id: str) -> dict[str, str]:
        state = hass.states.get(entity_id)
        return {"entity_id": entity_id, "friendly_name": state.name if state is not None else entity_id}

    return [
        {
            "id": choice.id,
            "name": choice.name,
            "selected": None if choice.selected_entity_id is None else named(choice.selected_entity_id),
            "source": choice.source,
            "candidates": [named(entity_id) for entity_id in choice.candidate_entity_ids],
        }
        for choice in soc_choices(hass)
    ]



def stored_site_current_source(entry: ConfigEntry) -> PhaseMeasurementSource | None:
    """The site's stored current source (`CONF_SITE_CURRENT_SOURCE`, e.g. an Easee Equalizer's one entity
    with the three phases as attributes), or `None`. A direct site reads it in place of `direct_L{n}`.
    """
    return source_from_dict(entry.data.get(CONF_SITE_CURRENT_SOURCE))


def current_site_values(entry: ConfigEntry) -> dict[str, Any]:
    """Every site field's stored value in the shape `changes`/`expected` use: `""` for an unconfigured
    entity field, the plain value otherwise. The `direct_L{n}` fields are `""` while a stored current
    source is read in their place, so what they would hold is never shown as what is read.
    """
    direct = {} if stored_site_current_source(entry) is not None else (entry.data.get(CONF_DIRECT_ENTITIES) or {})
    derived = entry.data.get(CONF_DERIVED_ENTITIES) or {}
    grid_total = grid_power_source_from_dict(entry.data.get(CONF_GRID_POWER_SOURCE))
    values: dict[str, Any] = {
        FIELD_GRID_POWER_SOURCE_POWER: "" if grid_total is None else grid_total.power,
        FIELD_GRID_POWER_SOURCE_EXPORT: "" if grid_total is None else (grid_total.power_export or ""),
        FIELD_MAIN_FUSE_A: entry.data.get(CONF_MAIN_FUSE_A),
        # Absent is the form's default, as the calculation reads it.
        FIELD_SAFETY_MARGIN_A: stored_safety_margin_a(entry.data),
        FIELD_IMPORT_TARGET_KW: stored_import_target_kw(entry.data),
        FIELD_MEASUREMENT_MODE: entry.data.get(CONF_MEASUREMENT_MODE, MEASUREMENT_MODE_DIRECT),
        FIELD_VOLTAGE_BETWEEN_PHASES: _voltage_text(entry),
        FIELD_MAX_AGE_S: entry.data.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S),
        FIELD_BATTERY_AGGREGATE_POWER: entry.data.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY) or "",
        FIELD_BATTERY_DISCHARGE_POWER: entry.data.get(CONF_BATTERY_DISCHARGE_POWER_ENTITY) or "",
        FIELD_HEAT_METER: entry.data.get(CONF_HEAT_METER_ENTITY) or "",
    }
    for field, key in FLAG_FIELDS.items():
        values[field] = bool(entry.data.get(key, False))
    for phase in PHASES:
        values[direct_field(phase)] = direct.get(phase) or ""
    for phase in PHASES:
        subvalues = derived.get(phase) or {}
        for sub in DERIVED_SUBFIELDS:
            values[derived_field(phase, sub)] = subvalues.get(sub) or ""
    return values


def import_target_error(changes: dict[str, Any]) -> FieldError | None:
    """`import_target_kw` in a write: `null` or `""` clears it, else a number within the bounds."""
    if FIELD_IMPORT_TARGET_KW not in changes:
        return None
    value = changes[FIELD_IMPORT_TARGET_KW]
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return FieldError(FIELD_IMPORT_TARGET_KW, ERR_INVALID_VALUE)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return FieldError(FIELD_IMPORT_TARGET_KW, ERR_INVALID_VALUE)
    if not math.isfinite(number) or not IMPORT_TARGET_MIN_KW <= number <= IMPORT_TARGET_MAX_KW:
        return FieldError(FIELD_IMPORT_TARGET_KW, ERR_INVALID_VALUE)
    return None


def _resulting_measurement_mode(entry: ConfigEntry, changes: dict[str, Any]) -> tuple[str, FieldError | None]:
    stored = entry.data.get(CONF_MEASUREMENT_MODE, MEASUREMENT_MODE_DIRECT)
    if FIELD_MEASUREMENT_MODE not in changes:
        return stored, None
    value = changes[FIELD_MEASUREMENT_MODE]
    if value not in (MEASUREMENT_MODE_DIRECT, MEASUREMENT_MODE_DERIVED):
        return stored, FieldError(FIELD_MEASUREMENT_MODE, ERR_INVALID_VALUE)
    return value, None


def _validate_bounded_number(changes: dict[str, Any], field: str, *, minimum: float) -> tuple[float | None, FieldError | None]:
    if field not in changes:
        return None, None
    try:
        value = float(changes[field])
    except (TypeError, ValueError):
        return None, FieldError(field, ERR_INVALID_VALUE)
    if value < minimum:
        return None, FieldError(field, ERR_INVALID_VALUE)
    return value, None


def site_field_errors(
    hass: HomeAssistant,
    *,
    entry: ConfigEntry,
    changes: dict[str, Any],
) -> list[FieldError]:
    """Every field error one site's proposed `changes` produces.

    Numbers are checked against the flow's bounds, `measurement_mode` against the two known values,
    and each touched entity field for existence and domain. Finally the resulting mode's whole
    per-phase set (submission plus stored values) must resolve to real entities, else `ERR_REQUIRED`
    on the missing field, so a mode switch or first save cannot leave per-phase fields half-filled.
    """
    errors: list[FieldError] = []
    numbers: dict[str, float] = {}
    for field, minimum in (
        (FIELD_MAIN_FUSE_A, MAIN_FUSE_MIN_A),
        (FIELD_SAFETY_MARGIN_A, SAFETY_MARGIN_MIN_A),
        (FIELD_MAX_AGE_S, MAX_AGE_MIN_S),
    ):
        number, error = _validate_bounded_number(changes, field, minimum=minimum)
        if error is not None:
            errors.append(error)
        elif number is not None:
            numbers[field] = number
    if FIELD_MAIN_FUSE_A in numbers or FIELD_SAFETY_MARGIN_A in numbers:
        # A margin at or above the main fuse leaves no current for any charger, whichever of the two
        # this write changes (the same rule as the options flow).
        stored = current_site_values(entry)
        fuse = numbers.get(FIELD_MAIN_FUSE_A, stored[FIELD_MAIN_FUSE_A])
        margin = numbers.get(FIELD_SAFETY_MARGIN_A, stored[FIELD_SAFETY_MARGIN_A])
        if (
            isinstance(fuse, (int, float))
            and isinstance(margin, (int, float))
            and margin >= fuse
        ):
            errors.append(
                FieldError(
                    FIELD_SAFETY_MARGIN_A if FIELD_SAFETY_MARGIN_A in numbers else FIELD_MAIN_FUSE_A,
                    ERR_INVALID_VALUE,
                )
            )

    if (target_error := import_target_error(changes)) is not None:
        errors.append(target_error)

    mode, mode_error = _resulting_measurement_mode(entry, changes)
    if mode_error is not None:
        errors.append(mode_error)
    if (voltage_error := _voltage_error(changes)) is not None:
        errors.append(voltage_error)

    for field in (FIELD_BATTERY_AGGREGATE_POWER, FIELD_BATTERY_DISCHARGE_POWER, FIELD_HEAT_METER, *GRID_POWER_SOURCE_FIELDS):
        if field in changes:
            value = changes[field]
            if value:
                _, error = _entity_ref(hass, field, value)
                if error is not None:
                    errors.append(error)

    for field in FLAG_FIELDS:
        if field in changes and not isinstance(changes[field], bool):
            errors.append(FieldError(field, ERR_INVALID_VALUE))

    if FIELD_APPLY_DETECTION in changes and (
        len(changes) != 1 or resolve_detection_candidate(hass, entry, changes[FIELD_APPLY_DETECTION]) is None
    ):
        errors.append(FieldError(FIELD_APPLY_DETECTION, ERR_INVALID_VALUE))

    for field in direct_fields() + derived_fields():
        if field not in changes:
            continue
        value = changes[field]
        if not value:
            if field in _OPTIONAL_PHASE_FIELDS or field in _OTHER_PHASE_FIELDS:
                # L2's and L3's meters may be cleared for a single-phase supply; whether the set that results is
                # whole is checked below.
                continue
            errors.append(FieldError(field, ERR_REQUIRED))
            continue
        _, error = _entity_ref(hass, field, value)
        if error is not None:
            errors.append(error)

    named = {field: changes[field] for field in direct_fields() + derived_fields() if changes.get(field)}
    failed_entities = {error.field for error in errors}
    errors.extend(
        FieldError(field, ERR_INVERTER_SENSOR)
        for field in inverter_fields(hass, named)
        if field not in failed_entities
    )

    failed_fields = {error.field for error in errors}
    current = current_site_values(entry)
    if (
        FIELD_GRID_POWER_SOURCE_POWER not in failed_fields
        and FIELD_GRID_POWER_SOURCE_EXPORT not in failed_fields
        and FIELD_APPLY_DETECTION not in changes
        and not changes.get(FIELD_GRID_POWER_SOURCE_POWER, current[FIELD_GRID_POWER_SOURCE_POWER])
        and changes.get(FIELD_GRID_POWER_SOURCE_EXPORT, current[FIELD_GRID_POWER_SOURCE_EXPORT])
    ):
        # The export half has no meaning alone: a pair is import minus export.
        errors.append(FieldError(FIELD_GRID_POWER_SOURCE_POWER, ERR_REQUIRED))
    if FIELD_APPLY_DETECTION in changes:
        # The detected candidate supplies the whole set; nothing else is required of this write.
        return errors
    def resulting(name: str) -> Any:
        return changes.get(name, current[name])

    # L1 alone (a single-phase supply) or all three phases: once L2 or L3 is given its meter, every phase needs one.
    measured = _measured_phases(mode, resulting)
    if mode == MEASUREMENT_MODE_DIRECT and stored_site_current_source(entry) is not None and site_phase_count(entry.data) == 3:
        # Entities named in place of a stored source that measures three phases replace it on all three: a site is
        # never made single-phase by naming L1 alone.
        measured = PHASES
    required_fields = tuple(
        field
        for field in (direct_fields() if mode == MEASUREMENT_MODE_DIRECT else required_derived_fields())
        if any(field.startswith(f"{prefix}_{phase}") for phase in measured for prefix in ("direct", "derived"))
    )
    if (
        mode == MEASUREMENT_MODE_DIRECT
        and stored_site_current_source(entry) is not None
        and not any(field in changes for field in direct_fields())
    ):
        # The stored current source measures the site's phases; naming one entity replaces it, and then L1, or all
        # three, are needed.
        required_fields = ()
    for field in required_fields:
        if field in failed_fields:
            continue
        if not resulting(field) and not _voltage_stands_in(field, resulting):
            errors.append(FieldError(field, ERR_REQUIRED))
    if mode != MEASUREMENT_MODE_DIRECT:
        # An export half on some phases only is no pair: on every phase the site measures or none (a half-filled
        # set reads the others as import and silently drops the sign of the meter).
        export_fields = [derived_field(phase, "power_export") for phase in measured]
        filled = [bool(changes.get(field, current[field])) for field in export_fields]
        if any(filled) and not all(filled):
            errors.extend(
                FieldError(field, ERR_REQUIRED)
                for field, has_value in zip(export_fields, filled, strict=True)
                if not has_value and field not in failed_fields
            )
    return errors


def _entity_field_descriptor(
    hass: HomeAssistant,
    *,
    field: str,
    scope: Scope,
    required: bool,
    writable: bool,
    current_entity_id: str | None,
    effective: dict[str, str] | None | Literal["configured"] = "configured",
    domains: tuple[str, ...] | None = None,
    none_choice: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if effective == "configured":
        effective = _effective_value(hass, current_entity_id, SOURCE_CONFIGURED)
    descriptor = {
        "field": field,
        "scope": scope,
        "kind": "entity",
        "required": required,
        "writable": writable,
        "current": _current_entity_value(hass, current_entity_id),
        "effective": effective,
        "allowed_domains": list(domains or (_ENTITY_DOMAIN[field],)),
        "allowed_device_classes": list(_ENTITY_DEVICE_CLASSES.get(field, ())),
    }
    if none_choice is not None:
        # Additive, `current_limit` and `energy_register_entity` only: whether "None" is offered and
        # whether it is the stored choice.
        descriptor["none"] = none_choice
    return descriptor


def _flag_descriptor(field: str, values: dict[str, Any]) -> dict[str, Any]:
    return {
        "field": field,
        "scope": "site",
        "kind": "flag",
        "required": False,
        "writable": True,
        "value": bool(values[field]),
    }


def heat_meter_setting_offered(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Whether the heat pump meter is offered as a setting: the site's house forecast found none, or more than one,
    by itself at its last refresh (`site/heat_meter.needs_setting`); offered while the site is not running."""
    controller = site_controller_for(hass, entry.entry_id)
    return controller is None or needs_setting(controller.house_forecast.heat.detected)


def site_field_descriptors(hass: HomeAssistant, entry: ConfigEntry) -> list[dict[str, Any]]:
    """`get_entity_config`'s `fields` entries for one site, all scoped `"site"`: main fuse, measurement
    mode, that mode's own per-phase meters (never both modes), battery aggregate power, max age.
    """
    values = current_site_values(entry)
    mode = values[FIELD_MEASUREMENT_MODE]
    descriptors: list[dict[str, Any]] = [
        {
            "field": FIELD_MAIN_FUSE_A,
            "scope": "site",
            "kind": "number",
            "required": True,
            "writable": True,
            "value": values[FIELD_MAIN_FUSE_A],
            "minimum": MAIN_FUSE_MIN_A,
        },
        {
            # Next to the fuse it protects: what load balancing keeps free below the main fuse.
            "field": FIELD_SAFETY_MARGIN_A,
            "scope": "site",
            "kind": "number",
            "required": False,
            "writable": True,
            "value": values[FIELD_SAFETY_MARGIN_A],
            "minimum": SAFETY_MARGIN_MIN_A,
        },
        {
            # Beside the fuse: the hourly mean of import the site aims to stay under (none while `null`).
            "field": FIELD_IMPORT_TARGET_KW,
            "scope": "site",
            "kind": "number",
            "required": False,
            "writable": True,
            "value": values[FIELD_IMPORT_TARGET_KW],
            "minimum": IMPORT_TARGET_MIN_KW,
        },
        {
            "field": FIELD_MEASUREMENT_MODE,
            "scope": "site",
            "kind": "enum",
            "required": True,
            "writable": True,
            "value": mode,
            "choices": [MEASUREMENT_MODE_DIRECT, MEASUREMENT_MODE_DERIVED],
        },
        _voltage_descriptor("site", values[FIELD_VOLTAGE_BETWEEN_PHASES]),
    ]
    phase_fields = direct_fields() if mode == MEASUREMENT_MODE_DIRECT else derived_fields()
    for field in phase_fields:
        descriptors.append(
            _entity_field_descriptor(
                hass,
                field=field,
                scope="site",
                # L2's and L3's meters may stay empty for a single-phase supply (`_measured_phases`).
                required=field not in _OPTIONAL_PHASE_FIELDS
                and field not in _OTHER_PHASE_FIELDS
                and not _voltage_stands_in(field, values.__getitem__),
                writable=True,
                current_entity_id=values[field] or None,
            )
        )
    descriptors.append(_flag_descriptor(FIELD_SITE_CURRENT_SIGNED, values))
    # The meter's total grid power, in both modes so a mode switch can set it in the same save: a direct
    # site needs it for solar and hybrid, a derived site ignores it for the surplus.
    for field in GRID_POWER_SOURCE_FIELDS:
        descriptors.append(
            _entity_field_descriptor(
                hass,
                field=field,
                scope="site",
                required=False,
                writable=True,
                current_entity_id=values[field] or None,
            )
        )
    # Listed in both modes so a switch to derived mode can set it in the same save. It negates the
    # per-phase power of a derived site and the total grid power of either mode.
    descriptors.append(_flag_descriptor(FIELD_GRID_POWER_INVERTED, values))
    for field in (FIELD_BATTERY_AGGREGATE_POWER, FIELD_BATTERY_DISCHARGE_POWER):
        descriptors.append(
            _entity_field_descriptor(
                hass,
                field=field,
                scope="site",
                required=False,
                writable=True,
                current_entity_id=values[field] or None,
            )
        )
    descriptors.append(_flag_descriptor(FIELD_BATTERY_POWER_INVERTED, values))
    if values[FIELD_HEAT_METER] or heat_meter_setting_offered(hass, entry):
        descriptors.append(
            _entity_field_descriptor(
                hass,
                field=FIELD_HEAT_METER,
                scope="site",
                required=False,
                writable=True,
                current_entity_id=values[FIELD_HEAT_METER] or None,
            )
        )
    descriptors.append(
        {
            "field": FIELD_MAX_AGE_S,
            "scope": "site",
            "kind": "number",
            "required": False,
            "writable": True,
            "value": values[FIELD_MAX_AGE_S],
            "minimum": MAX_AGE_MIN_S,
        }
    )
    return descriptors


# ---- Detection, warnings and measurement state for the card ------------------------------------


def resolve_detection_candidate(
    hass: HomeAssistant, entry: ConfigEntry, candidate_id: Any
) -> MeterCandidate | BatteryCandidate | ChargerCurrentOffer | None:
    """The candidate `candidate_id` names in a fresh detection, or `None` (never a caller-made one)."""
    if not isinstance(candidate_id, str):
        return None
    if candidate_id.startswith(CHARGER_CURRENT_OFFER_PREFIX):
        return next(
            (offer for offer in charger_current_offers(hass, entry) if offer.candidate_id == candidate_id), None
        )
    detection = site_detection(hass, entry)
    for candidate in (*detection.meters, *detection.batteries):
        if candidate.candidate_id == candidate_id:
            return candidate
    return None


def _measurement_entity_ids(entry: ConfigEntry) -> set[str]:
    data = entry.data
    entity_ids: set[str] = set()
    mode = data.get(CONF_MEASUREMENT_MODE)
    if mode == MEASUREMENT_MODE_DIRECT:
        entity_ids.update(value for value in (data.get(CONF_DIRECT_ENTITIES) or {}).values() if value)
        source = source_from_dict(data.get(CONF_SITE_CURRENT_SOURCE))
        if source is not None:
            entity_ids.update(
                {source.entity_id} if source.entity_id else set(source.entity_ids.values() if source.entity_ids else ())
            )
    elif mode == MEASUREMENT_MODE_DERIVED:
        for phase_entities in (data.get(CONF_DERIVED_ENTITIES) or {}).values():
            entity_ids.update(value for value in (phase_entities or {}).values() if value)
    grid_total = grid_power_source_from_dict(data.get(CONF_GRID_POWER_SOURCE))
    if grid_total is not None:
        entity_ids.update(grid_total.entity_ids)
    for key in (CONF_BATTERY_AGGREGATE_POWER_ENTITY, CONF_BATTERY_DISCHARGE_POWER_ENTITY):
        if data.get(key):
            entity_ids.add(data[key])
    return entity_ids


def _external_balancer_warnings(hass: HomeAssistant) -> list[dict[str, Any]]:
    """One warning when an integration that balances a charger's installation-wide limit through its own
    cloud (Perific for Zaptec) is set up beside a SpotNav charger of that platform: the charger is
    started and stopped only, and its limit is not written.
    """
    balancer = external_balancer(hass)
    if balancer is None:
        return []
    for charger in hass.config_entries.async_entries(DOMAIN):
        profile = profile_for(charger.data.get(CONF_CHARGER_PLATFORM))
        if profile is not None and profile.policy.installation_wide:
            return [
                {
                    "code": "external_current_balancer",
                    "integration": balancer,
                    "entity_id": None,
                    "interval_s": None,
                    "option": None,
                    "device_name": profile.name,
                    "phases": [],
                }
            ]
    return []


def _slow_meter_warnings(hass: HomeAssistant, controller: Any) -> list[dict[str, Any]]:
    """One `meter_updates_slowly` per device (or entity, without one) whose measurement entities report
    too seldom for load balancing (`site/meter_cadence.py`): `device_name` names it, `interval_s` is the
    longest of its entities' intervals. Load balancing is held while one it reads is listed; solar and
    planning go on with a longer age limit.
    """
    if controller is None:
        return []
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    groups: dict[str, dict[str, Any]] = {}
    for entity_id, interval_s in sorted(controller.slow_meters.items()):
        registered = registry.async_get(entity_id)
        device = (
            devices.async_get(registered.device_id) if registered is not None and registered.device_id else None
        )
        key = device.id if device is not None else entity_id
        name = (device.name_by_user or device.name) if device is not None else None
        group = groups.setdefault(
            key,
            {
                "code": "meter_updates_slowly",
                "integration": registered.platform if registered is not None else None,
                "entity_id": entity_id,
                "interval_s": round(interval_s, 1),
                "option": None,
                "device_name": name or _friendly(hass, entity_id),
                "phases": [],
            },
        )
        group["interval_s"] = max(group["interval_s"], round(interval_s, 1))
    return list(groups.values())


def site_measurement_info(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """The `measurement`, `warnings` and `detection` blocks of `get_entity_config`'s `site`.

    * `measurement`: the mode, how each phase's current is obtained (`measured`, `apparent`,
      `reactive` or `estimated`) and whether any is an estimate, with the power factor assumed.
    * `warnings`: the phases that make the measurement unusable and why (`measurement_unhealthy`, first),
      measurement sources whose integration updates more slowly than the site's maximum age (naming the
      integration's option where known), measurement entities seen to report too seldom for load
      balancing (`meter_updates_slowly`), and devices with their own load balancing.
    * `detection`: the fresh meter and battery candidates and whether the stored setup is one.
    """
    controller = site_controller_for(hass, entry.entry_id)
    result = None if controller is None else controller.result
    measurement = {
        "mode": entry.data.get(CONF_MEASUREMENT_MODE, MEASUREMENT_MODE_DIRECT),
        "current_estimated": bool(result is not None and result.current_estimated),
        "assumed_power_factor": None if result is None else result.estimated_power_factor,
        "basis": {phase: (None if result is None else result.phase_current_basis.get(phase)) for phase in PHASES},
        "current_source": _current_source_row(hass, stored_site_current_source(entry)),
    }

    registry = er.async_get(hass)
    platforms: dict[str, str] = {}
    for entity_id in _measurement_entity_ids(entry):
        registered = registry.async_get(entity_id)
        if registered is not None:
            platforms[entity_id] = registered.platform
    max_age_s = float(entry.data.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
    warnings: list[dict[str, Any]] = [
        {
            "code": warning.code,
            "integration": warning.integration,
            "entity_id": warning.entity_id,
            "interval_s": warning.interval_s,
            "option": warning.option,
            "device_name": None,
            "phases": [],
        }
        for warning in freshness_warnings(platforms, max_age_s)
    ]
    warnings.extend(_slow_meter_warnings(hass, controller))
    for own in find_own_load_balancing_from_hass(hass):
        warnings.append(
            {
                "code": "own_load_balancing",
                "integration": own.integration,
                "entity_id": None,
                "interval_s": None,
                "option": None,
                "device_name": own.device_name,
                "phases": [],
            }
        )

    warnings.extend(_external_balancer_warnings(hass))
    battery_limit = battery_import_limit(hass, entry)
    if battery_limit is not None and battery_limit.differs:
        warnings.append(
            {
                "code": BATTERY_LIMIT_WARNING,
                "integration": battery_limit.integration,
                "entity_id": battery_limit.entity_id,
                "interval_s": None,
                "option": None,
                "device_name": None,
                "phases": [],
                "limits_a": {
                    "battery": round(battery_limit.battery_a, 1),
                    "spotnav": round(battery_limit.spotnav_a, 1),
                },
            }
        )
    problem = None if controller is None else controller.measurement_problem
    if problem is not None:
        warnings.insert(
            0,
            {
                "code": "measurement_unhealthy",
                "integration": None,
                "entity_id": None,
                "interval_s": problem.max_age_s,
                "option": None,
                "device_name": None,
                # The phases that read nothing usable (`no_value`) or are older than `interval_s` (`stale`).
                "phases": [
                    {
                        "phase": item.phase,
                        "cause": item.cause,
                        "entity_id": item.entity_id,
                        "age_s": None if item.age_s is None else round(item.age_s, 1),
                    }
                    for item in problem.phases
                ],
                # The meter's sensors that are unavailable together, and whether they are a known inverter
                # integration's (it may be in standby); empty and false otherwise.
                "unavailable_entities": list(problem.unavailable_entities),
                "inverter": problem.inverter,
                # The phases that read a negative current while the site is not set to read a signed
                # one: the meter reports export as negative, and "Grid current is signed" is the fix.
                "negative_phases": list(problem.negative_phases),
            },
        )
    for warning in warnings:
        # Only the battery limit warning states the two limits, and only the measurement's the sensors
        # that are unavailable together.
        warning.setdefault("limits_a", None)
        warning.setdefault("unavailable_entities", [])
        warning.setdefault("inverter", False)
        warning.setdefault("negative_phases", [])
    detection = site_detection(hass, entry)
    return {
        "measurement": measurement,
        "warnings": warnings,
        "detection": {
            "meters": [_meter_row(hass, entry, candidate) for candidate in detection.meters],
            "batteries": [_battery_row(hass, candidate) for candidate in detection.batteries],
            "chargers": [_charger_current_row(offer) for offer in charger_current_offers(hass, entry)],
        },
    }


def _friendly(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    return state.name if state is not None else entity_id


def _current_source_row(hass: HomeAssistant, source: PhaseMeasurementSource | None) -> dict[str, Any] | None:
    """`measurement.current_source`: the stored source a direct site reads its phase currents from in
    place of `direct_L{n}`, or `None`. `attributes`: one entity (`entity_id`, `name`) and the attribute
    per phase; `separate_entities`: an entity per phase in `entity_ids`.
    """
    if source is None:
        return None
    if source.kind == "attributes" and source.entity_id:
        return {
            "kind": "attributes",
            "entity_id": source.entity_id,
            "name": _friendly(hass, source.entity_id),
            "attributes": {phase: (source.attributes or {}).get(phase) for phase in PHASES},
            "entity_ids": None,
        }
    return {
        "kind": "separate_entities",
        "entity_id": None,
        "name": None,
        "attributes": None,
        "entity_ids": {phase: (source.entity_ids or {}).get(phase) for phase in PHASES},
    }


def meter_applied(entry: ConfigEntry, candidate: MeterCandidate) -> bool:
    """Whether the site's stored meter setup is already what applying `candidate` would write."""
    applied = apply_meter_candidate(entry.data, candidate)
    return all(
        _applied_value(key, applied.get(key)) == _applied_value(key, entry.data.get(key))
        for key in _APPLIED_KEYS
    )


def _meter_row(hass: HomeAssistant, entry: ConfigEntry, candidate: MeterCandidate) -> dict[str, Any]:
    active = meter_applied(entry, candidate)
    return {
        "id": candidate.candidate_id,
        "integration": candidate.integration,
        "title": candidate.title,
        "mode": candidate.mode,
        "confidence": candidate.confidence,
        "current_signed": candidate.signed_current,
        "power_inverted": candidate.power_inverted,
        "estimated": candidate.estimated,
        "disabled_entities": list(candidate.disabled_entity_ids),
        "entities": [
            {
                "role": item.role,
                "phase": item.phase,
                "entity_id": item.entity_id,
                "friendly_name": _friendly(hass, item.entity_id),
                "disabled": item.disabled,
            }
            for item in candidate.entities
        ],
        "warnings": list(candidate.warnings),
        "applied": active,
    }


def _charger_current_row(offer: ChargerCurrentOffer) -> dict[str, Any]:
    """A member charger's own current sensors, offered for its wiring (`site/charger_current_offer.py`)."""
    return {
        "id": offer.candidate_id,
        "charger_name": offer.charger_name,
        "integration": offer.sensors.integration,
        "sensors": offer.sensors.sensors_text,
        "entity_ids": list(offer.sensors.entity_ids),
        "disabled_entities": list(offer.disabled_entity_ids),
    }


def _battery_row(hass: HomeAssistant, candidate: BatteryCandidate) -> dict[str, Any]:
    return {
        "id": candidate.candidate_id,
        "integration": candidate.integration,
        "title": candidate.title,
        "entity_id": candidate.entity_id,
        "friendly_name": _friendly(hass, candidate.entity_id),
        "inverted": candidate.inverted,
        "discharge_entity_id": candidate.discharge_entity_id,
        "disabled_entities": list(candidate.disabled_entity_ids),
    }


# Flags a site stored before they existed read as off, so an absent flag equals False here.
_APPLIED_FLAG_KEYS: Final = frozenset({CONF_SITE_CURRENT_SIGNED, CONF_GRID_POWER_INVERTED})


def _applied_value(key: str, value: Any) -> Any:
    if key == CONF_GRID_POWER_SOURCE:
        # Absent, empty and unreadable all mean "no total".
        return grid_power_source_from_dict(value)
    return bool(value) if key in _APPLIED_FLAG_KEYS else value


_APPLIED_KEYS: Final = (
    CONF_MEASUREMENT_MODE,
    CONF_DIRECT_ENTITIES,
    CONF_DERIVED_ENTITIES,
    CONF_SITE_CURRENT_SIGNED,
    CONF_SITE_CURRENT_SOURCE,
    CONF_GRID_POWER_INVERTED,
    CONF_GRID_POWER_SOURCE,
)
