"""An inverter's own phase sensors picked as the site's grid meter.

Load balancing protects the main fuse with what the grid meter measures at the connection point. An inverter's own
phase current or phase power is only what passes through the inverter: the house's loads and a charger fed straight
from the grid never show in it, so a site measured on it believes the fuse has room it does not have (a Sigenergy
site set up on `inverter_phase_{a,b,c}_current` and `plant_phase_{a,b,c}_active_power`, 16 Dec 2026).

`INVERTER_SENSORS` names such sensors of integrations SpotNav knows, each from code already read (the meter rows and
their notes in `site_detection.py`, the battery adapters' `plant_phase_power` in `battery/adapters.py`), matched as
the meter rows are: the integration by `platform`, the entity by its `unique_id` (never its entity id or name), and
where an integration speaks for several makers, the device's manufacturer.

Only the fuse's own readings are held to it (`fuse_meter_entities`): the direct currents, the derived powers,
currents, reactive and apparent powers, and the site's current source. A voltage is not: an inverter's phase voltage
is the grid's at the house (Sigenergy's grid sensor reports none, and its detected candidate takes the inverter's).

The flows refuse such a pick (`site_details_inverter_errors`) and pre-fill the grid meter's sensor of the same
integration where detection finds one (`grid_meter_suggestion`); a site already saved so is held as for a lost meter
until its meter is set right (`site_capacity_controller/inverter_meter.py`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from ..device_facts import device_fact
from ..const import (
    CONF_DERIVED_ENTITIES,
    CONF_DIRECT_ENTITIES,
    CONF_MEASUREMENT_MODE,
    CONF_SITE_CURRENT_SOURCE,
    MEASUREMENT_MODE_DERIVED,
    MEASUREMENT_MODE_DIRECT,
)
from .measurement_source import source_from_dict
from .site_capacity import PHASES
from .site_detection import detect_site_from_hass

#: The form's error code for such a pick (the flows' `inverter_sensor_not_grid_meter`, the card's field error).
ERROR_INVERTER_SENSOR: Final = "inverter_sensor_not_grid_meter"

#: The derived roles the fuse is reckoned from; `voltage` is left out (see the module).
FUSE_DERIVED_ROLES: Final = ("power", "power_export", "reactive_power", "apparent_power", "current")


@dataclass(frozen=True, slots=True)
class InverterSensor:
    """One integration's inverter-side phase sensors: `pattern` finds the lower-cased unique id, `reject` (if any)
    must not, and `manufacturer` (a lower-case part, or several of which one is enough) must be the device's."""

    platforms: tuple[str, ...]
    pattern: re.Pattern[str]
    reject: re.Pattern[str] | None = None
    manufacturer: tuple[str, ...] | None = None


INVERTER_SENSORS: Final[tuple[InverterSensor, ...]] = (
    # Sigenergy (`sigen`): the inverter's own phase current (`<n>_inverter_phase_a_current`) and the plant's AC power
    # per phase (registers 30015/30017/30019, `battery/adapters.py` `plant_phase_power`), both the inverter side. The
    # grid point is `plant_grid_sensor_phase_*` (the meter row), which `(?:^|_)plant_phase_` never finds.
    InverterSensor(("sigen",), re.compile(r"(?:^|_)inverter_phase_[abc]_current$")),
    InverterSensor(("sigen",), re.compile(r"(?:^|_)plant_phase_[abc]_active_power$")),
    # Ferroamp EnergyHub: `pinv-L1..L3`, the inverter's power per phase (`battery/adapters.py`); the grid is `iext`.
    InverterSensor(("ferroamp",), re.compile(r"_ehub-pinv-l[123]$")),
    # FoxESS Modbus: `inv_current_R/S/T` is the inverter's own current (the meter row's note).
    InverterSensor(("foxess_modbus",), re.compile(r"(?:^|_)inv_current_[rst]$")),
    # SolaX Modbus, the Growatt and Solinteg plugins: `grid_current_l1..3` is the inverter's output (the meter rows'
    # notes), told by the device's manufacturer as the rows are.
    InverterSensor(
        ("solax_modbus",),
        re.compile(r"(?:^|_)grid_current_l[123]$"),
        manufacturer=("growatt", "solinteg", "gabriel c."),
    ),
    # Home Assistant core's SolarEdge Modbus: the inverter's `<serial>_ac_current_phase_a`; the meter's has `_meter_`.
    InverterSensor(("solaredge_modbus",), re.compile(r"_ac_current_phase_[abc]$"), reject=re.compile(r"_meter_")),
)


def is_inverter_sensor(platform: str | None, unique_id: str | None, manufacturer: str | None = None) -> bool:
    """Whether a registry entity of `platform` with `unique_id` (its device's `manufacturer`) is an inverter's own
    phase sensor of `INVERTER_SENSORS`."""
    if not platform or not unique_id:
        return False
    text = str(unique_id).lower()
    maker = (manufacturer or "").lower()
    for sensor in INVERTER_SENSORS:
        if platform not in sensor.platforms or not sensor.pattern.search(text):
            continue
        if sensor.reject is not None and sensor.reject.search(text):
            continue
        if sensor.manufacturer is not None and not any(part in maker for part in sensor.manufacturer):
            continue
        return True
    return False


def inverter_entity_ids(hass: HomeAssistant, entity_ids: Iterable[str]) -> tuple[str, ...]:
    """The entities of `entity_ids` that are an inverter's own phase sensors, by the registry (an entity it does not
    know is none: nothing to tell it by), in order and once each."""
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    found: list[str] = []
    for entity_id in dict.fromkeys(entity_ids):
        entry = registry.async_get(entity_id) if isinstance(entity_id, str) and entity_id else None
        if entry is None:
            continue
        device = devices.async_get(entry.device_id) if entry.device_id else None
        if is_inverter_sensor(entry.platform, entry.unique_id, device_fact(devices, device, "manufacturer")):
            found.append(entity_id)
    return tuple(found)


def fuse_meter_entities(config: Mapping[str, Any]) -> tuple[str, ...]:
    """Every entity the site's fuse is reckoned from (see the module), in the stored mode only."""
    found: list[str] = []
    mode = config.get(CONF_MEASUREMENT_MODE)
    if mode == MEASUREMENT_MODE_DIRECT:
        direct = config.get(CONF_DIRECT_ENTITIES) or {}
        found.extend(entity_id for phase in PHASES if isinstance(entity_id := direct.get(phase), str))
        source = source_from_dict(config.get(CONF_SITE_CURRENT_SOURCE))
        if source is not None:
            if source.entity_id:
                found.append(source.entity_id)
            found.extend((source.entity_ids or {}).values())
    elif mode == MEASUREMENT_MODE_DERIVED:
        derived = config.get(CONF_DERIVED_ENTITIES) or {}
        for phase in PHASES:
            entities = derived.get(phase) or {}
            found.extend(
                entities[role] for role in FUSE_DERIVED_ROLES if isinstance(entities.get(role), str) and entities[role]
            )
    return tuple(dict.fromkeys(entity_id for entity_id in found if entity_id))


def site_inverter_entities(hass: HomeAssistant, config: Mapping[str, Any]) -> tuple[str, ...]:
    """The inverter's own sensors among what the site's fuse is reckoned from: none on a site measured right."""
    return inverter_entity_ids(hass, fuse_meter_entities(config))


def source_inverter_entities(hass: HomeAssistant, source: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The inverter's own sensors a stored site current source (`source_to_dict`) reads; none for `None`."""
    if not source:
        return ()
    config = {CONF_MEASUREMENT_MODE: MEASUREMENT_MODE_DIRECT, CONF_SITE_CURRENT_SOURCE: source}
    return inverter_entity_ids(hass, fuse_meter_entities(config))


def _form_fields(details: Mapping[str, Any], mode: str | None = None) -> list[tuple[str, str, str]]:
    """`(field, phase, role)` of every fuse field `details` fills, by the flows' and the card's field names
    (`direct_L1`, `derived_L1_power`...): those of `mode`, or of both modes."""
    fields: list[tuple[str, str, str]] = []
    for phase in PHASES:
        if mode in (None, MEASUREMENT_MODE_DIRECT):
            fields.append((f"direct_{phase}", phase, "current"))
        if mode in (None, MEASUREMENT_MODE_DERIVED):
            fields.extend((f"derived_{phase}_{role}", phase, role) for role in FUSE_DERIVED_ROLES)
    return [(field, phase, role) for field, phase, role in fields if details.get(field)]


def inverter_fields(hass: HomeAssistant, values: Mapping[str, Any]) -> tuple[str, ...]:
    """The fuse fields of `values` (either mode's names, see `_form_fields`) given an inverter's own sensor."""
    fields = _form_fields(values)
    refused = set(inverter_entity_ids(hass, (str(values[field]) for field, _phase, _role in fields)))
    return tuple(field for field, _phase, _role in fields if values[field] in refused)


def site_details_inverter_errors(
    hass: HomeAssistant, details: Mapping[str, Any], mode: str, *, skip_direct_fields: bool = False
) -> tuple[dict[str, str], dict[str, Any]]:
    """`(errors, refilled)` for a `site_details` submission: `ERROR_INVERTER_SENSOR` on each fuse field given an
    inverter's own sensor, and the submission with those fields pre-filled by the grid meter's sensor where detection
    finds one (`grid_meter_suggestion`), else emptied (`None`), as the suggested values of the form shown again. No errors: `refilled` is `details`."""
    if skip_direct_fields:
        return {}, dict(details)
    fields = _form_fields(details, mode)
    refused = set(inverter_entity_ids(hass, (str(details[field]) for field, _phase, _role in fields)))
    errors = {field: ERROR_INVERTER_SENSOR for field, _phase, _role in fields if details[field] in refused}
    refilled = dict(details)
    if not errors:
        return errors, refilled
    for field, phase, role in fields:
        if field not in errors:
            continue
        suggestion = grid_meter_suggestion(hass, str(details[field]), phase, role)
        if suggestion is None:
            refilled[field] = None
            continue
        refilled[field] = suggestion
        export_field = f"derived_{phase}_power_export"
        if role == "power" and refilled.get(export_field) == suggestion:
            # The grid meter's power was given as the export half: power less itself reads 0 A.
            refilled[export_field] = None
    return errors, refilled


def grid_meter_suggestion(hass: HomeAssistant, entity_id: str, phase: str, role: str) -> str | None:
    """The grid meter's sensor for `phase` and `role` from the same integration (config entry) as the inverter's
    `entity_id`, as registry detection finds it, enabled; else `None`."""
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return None
    for candidate in detect_site_from_hass(hass).meters:
        if candidate.integration != entry.platform:
            continue
        for item in candidate.entities:
            if item.phase != phase or item.role != role or item.disabled:
                continue
            other = er.async_get(hass).async_get(item.entity_id)
            if other is not None and other.config_entry_id == entry.config_entry_id:
                return item.entity_id
    return None
