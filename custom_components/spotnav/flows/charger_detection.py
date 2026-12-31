"""Find a charger's controls from its device, by platform and key.

The device is chosen first; then the entities **of that device and of that integration** are matched
by the platform's known `translation_key` or `unique_id` tail (`execution/charger_profiles.py`),
never by entity id or friendly name, which change with language and version. A charger that lives
on both OCPP and its vendor cloud is common, so entities of any other integration on the same device
are ignored. The entity *registry* is read, not only states: an entity that is disabled by default
(Easee's current, Peblar's phase currents) is found and reported so the flow can offer to enable it.

Nothing here writes anything or talks to a charger. `detect_charger` returns what it found and what
it could not; every field is a suggestion the person confirms and can change in the card.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from ..const import CURRENT_CONTROL_EASEE, CURRENT_CONTROL_NUMBER, CURRENT_CONTROL_POWER
from ..device_facts import device_above
from ..execution.chargers.easee import EASEE_LIMIT_SENSOR_KEY
from ..execution.chargers.registry import external_balancer
from ..execution.chargers.zaptec import single_charger_installation
from ..execution.charger_entities import (
    control_scope,
    EntityMatcher,
    is_current_sensor,
    option_for,
    own_mode_conflicts,
    OwnModeConflict,
    unit_is_amps,
)
from ..execution.other_controllers import other_controllers, OtherController
from ..execution.charger_profiles import (
    entity_matches_keys,
    PlatformProfile,
    PATH_BUTTONS,
    PATH_BUTTONS_TOGGLE,
    PATH_EASEE,
    PATH_NUMBER_PAUSE,
    PATH_SELECT,
    PATH_SELECT_APPROVE,
    PATH_SELECT_RESTORE,
    PATH_SWITCH,
    PATH_SWITCH_ASSUMED,
    PATH_SWITCH_BUDGET,
    device_profile,
    profile_for,
    PROFILES,
    register_owner,
    ROLE_CHARGER,
    ROLE_EXTERNAL_CONTROLLER,
    ROLE_MEASUREMENT_ONLY,
)

_LOGGER = logging.getLogger(__name__)

_POWER_UNITS: Final = ("kw", "w")
_PHASE_LIMIT: Final = 3


@dataclass(slots=True)
class DetectedCharger:
    """What detection found for one device. Every entity field is an entity id or `None`."""

    device_id: str
    device_name: str
    platform: str | None
    role: str | None
    charge_control: str | None = None
    #: `{"kind": ...}`, as `CONF_CONTROL_PATH` stores it.
    control_path: dict[str, Any] | None = None
    current_limit: str | None = None
    #: `CURRENT_CONTROL_NUMBER`, `CURRENT_CONTROL_EASEE` or `""`: what to suggest, never applied
    #: without the person's confirmation.
    current_control: str = ""
    energy_register: str | None = None
    #: A per-session register (resets), offered only when no lifetime one exists.
    session_energy_register: str | None = None
    #: With no lifetime register, the charger's own power sensor SpotNav counts its energy from
    #: (`PlatformProfile.energy_power_keys`).
    energy_power_entity: str | None = None
    charging_state: dict[str, Any] | None = None
    current_entities: list[str] = field(default_factory=list)
    conflicts: list[OwnModeConflict] = field(default_factory=list)
    #: Entities found but disabled in the registry that would improve control or measurement.
    disabled_useful: list[str] = field(default_factory=list)
    #: Why something was not found or not suggested, as stable codes.
    notes: list[str] = field(default_factory=list)
    #: Another controller (evcc, openWB) owns or may own the charger: warn, suggest nothing.
    external_controller: bool = False
    #: evcc or openWB is installed somewhere in Home Assistant (not this device's own integration): it
    #: may control this charger, so the flow warns, but detection still suggests; an Easee charger has
    #: no entity to choose by hand and could not be set up at all without the suggestion.
    external_installed: bool = False
    #: The domain of an integration that balances this charger's installation-wide current limit through
    #: its own cloud (Perific for Zaptec): the current is not suggested, start and stop only.
    balanced_by: str | None = None
    #: Other integrations that switch or limit this charger (or, for the installation, any charger) by
    #: themselves: warn, still suggest (`execution.other_controllers`).
    controllers: list[OtherController] = field(default_factory=list)

    @property
    def found_control(self) -> bool:
        return self.charge_control is not None and self.control_path is not None


def external_controller_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Config entries of integrations that are themselves a charger's controller (evcc, openWB)."""
    domains = {p.platform for p in PROFILES.values() if p.role == ROLE_EXTERNAL_CONTROLLER}
    return [entry for domain in sorted(domains) for entry in hass.config_entries.async_entries(domain)]


def identifier_domains(device: dr.DeviceEntry) -> list[str]:
    """The domains of a device's identifiers, sorted. An identifier is normally `(domain, id)`, but
    some integrations register longer tuples, so only the first element is read."""
    return sorted(
        {
            identifier[0]
            for identifier in device.identifiers
            if isinstance(identifier, tuple) and identifier and isinstance(identifier[0], str)
        }
    )


def _device_platform(hass: HomeAssistant, device: dr.DeviceEntry, entries: list[er.RegistryEntry]) -> str | None:
    """The profile the device is a charger of (its `profile_key`): of the first of its identifiers' domains that has
    a profile, else of the first entity platform that has one, and of that platform's kind of charger the device is
    (`device_profile`: Sigenergy's AC charger beside its DC one).
    """
    for domain in identifier_domains(device):
        if domain in PROFILES:
            return _profile_key(domain, entries)
    for entry in entries:
        if entry.platform in PROFILES:
            return _profile_key(entry.platform, entries)
    return None


def _profile_key(platform: str, entries: list[er.RegistryEntry]) -> str:
    profile = device_profile(platform, entries)
    return platform if profile is None else profile.profile_key


def _unit_is_power(hass: HomeAssistant, entry: er.RegistryEntry) -> bool:
    """Whether a number takes a power (kW or W), by its state's unit or, before it has one, its registry unit."""
    state = hass.states.get(entry.entity_id)
    unit = state.attributes.get("unit_of_measurement") if state is not None else None
    unit = unit or entry.unit_of_measurement
    return bool(unit) and str(unit).strip().lower() in _POWER_UNITS


def is_charger_device(profile: PlatformProfile, entries: list[er.RegistryEntry]) -> bool:
    """Whether a device of the profile's platform is a charger: any device, unless the profile names the keys only a
    charger's device carries (`PlatformProfile.device_keys`: Sigenergy's plant and inverters share its platform)."""
    if not profile.device_keys:
        return True
    return any(
        entry.platform == profile.platform
        and entity_matches_keys(translation_key=entry.translation_key, unique_id=entry.unique_id, keys=profile.device_keys)
        for entry in entries
    )


def _detect_own_solar_phase(found: DetectedCharger, matcher: EntityMatcher) -> None:
    """The charger's own phase setting beside its own solar regulation, a select or a switch, stored with the path."""
    rule = matcher.profile.start_stop
    if rule is None or found.control_path is None or not rule.own_solar_phase_keys:
        return
    phase_setting = matcher.first_connector("select", rule.own_solar_phase_keys) or matcher.first_connector(
        "switch", rule.own_solar_phase_keys
    )
    if phase_setting is not None:
        found.control_path["own_solar_phase_entity"] = phase_setting.entity_id


def _detect_own_solar_select(hass: HomeAssistant, found: DetectedCharger, matcher: EntityMatcher) -> None:
    """A switch path's own solar regulation, on the charger's own mode select beside the switch (a Peblar's smart
    charging), where its profile names one and the select offers both the solar option and the one that charges as
    commanded: stored with the path, the sun is handed to it (`ChargingController.own_solar_regulation`)."""
    rule = matcher.profile.start_stop
    if rule is None or found.control_path is None or not rule.own_solar_select_keys:
        return
    entry = matcher.first_connector("select", rule.own_solar_select_keys)
    if entry is None or entry.disabled_by is not None:
        return
    state = hass.states.get(entry.entity_id)
    options = [str(o) for o in (state.attributes.get("options") or [])] if state is not None else []
    own_solar = option_for(options, rule.own_solar_options)
    off = option_for(options, rule.own_solar_off_options)
    if own_solar is None or off is None:
        return
    found.control_path["own_solar_select"] = entry.entity_id
    found.control_path["own_solar_option"] = own_solar
    found.control_path["own_solar_off_option"] = off
    _detect_own_solar_phase(found, matcher)


def _detect_start_stop(
    hass: HomeAssistant, found: DetectedCharger, matcher: EntityMatcher, device: dr.DeviceEntry
) -> None:
    rule = matcher.profile.start_stop
    if rule is None:
        found.notes.append("no_start_stop")
        return
    if rule.kind in (PATH_SWITCH, PATH_SWITCH_BUDGET, PATH_SWITCH_ASSUMED):
        entry = matcher.first_connector("switch", rule.keys)
        if entry is None:
            found.notes.append("no_charge_switch")
            return
        found.charge_control = entry.entity_id
        found.control_path = {"kind": rule.kind, "entity_id": entry.entity_id, "inverted": rule.inverted}
        if entry.disabled_by is not None:
            found.disabled_useful.append(entry.entity_id)
        _detect_own_solar_select(hass, found, matcher)
        return
    if rule.kind in (PATH_SELECT, PATH_SELECT_RESTORE, PATH_SELECT_APPROVE):
        entry = matcher.first_connector("select", rule.keys)
        if entry is None:
            found.notes.append("no_charge_select")
            return
        state = hass.states.get(entry.entity_id)
        options = [str(o) for o in (state.attributes.get("options") or [])] if state is not None else []
        start = option_for(options, rule.start_options)
        stop = option_for(options, rule.stop_options)
        if start is None or stop is None:
            # The options are the integration's own words; never guess which one starts a charge.
            found.notes.append("select_options_not_recognised")
            return
        found.charge_control = entry.entity_id
        found.control_path = {
            "kind": rule.kind,
            "entity_id": entry.entity_id,
            "start_option": start,
            "stop_option": stop,
        }
        own_solar = option_for(options, rule.own_solar_options)
        if own_solar is not None:
            # The charger's own solar regulation, where its profile names one and the select offers it: stored with
            # the path, the sun is handed to it (`ChargingController.own_solar_regulation`).
            found.control_path["own_solar_option"] = own_solar
            _detect_own_solar_phase(found, matcher)
        return
    if rule.kind in (PATH_BUTTONS, PATH_BUTTONS_TOGGLE):
        start_entry = matcher.first_connector("button", rule.start_keys)
        stop_entry = matcher.first_connector("button", rule.stop_keys)
        if start_entry is None or stop_entry is None:
            found.notes.append("no_button_pair")
            return
        found.charge_control = start_entry.entity_id
        found.control_path = {
            "kind": rule.kind,
            "start_entity_id": start_entry.entity_id,
            "stop_entity_id": stop_entry.entity_id,
        }
        return
    if rule.kind == PATH_NUMBER_PAUSE:
        # A pause is 0 A written to the current number, so the number is part of the path; the start
        # button (pressed only while the charger waits for authorization) is the charge control.
        number = matcher.first_connector("number", rule.keys)
        start_entry = matcher.first_connector("button", rule.start_keys)
        if number is None or start_entry is None:
            found.notes.append("no_number_pause_pair")
            return
        found.charge_control = start_entry.entity_id
        found.control_path = {
            "kind": PATH_NUMBER_PAUSE,
            "start_entity_id": start_entry.entity_id,
            "number_entity_id": number.entity_id,
        }
        return
    if rule.kind == PATH_EASEE:
        # No entity starts an Easee; the status sensor identifies the charger and is watched.
        status = matcher.first_connector("sensor", matcher.profile.status_keys)
        found.charge_control = status.entity_id if status is not None else None
        found.control_path = {"kind": PATH_EASEE, "device_id": found.device_id}
        if status is None:
            found.notes.append("no_status_sensor")
            found.control_path = None


def _detect_current(
    hass: HomeAssistant, found: DetectedCharger, matcher: EntityMatcher, device: dr.DeviceEntry
) -> None:
    profile = matcher.profile
    if profile.power_keys:
        # A power, not a current (a DC charger): the number in kW is the control, written as the power of three
        # phases (`execution/chargers/sigenergy.py`).
        power = matcher.first("number", profile.power_keys)
        if power is None:
            found.notes.append("no_current_number")
            return
        if not _unit_is_power(hass, power):
            found.notes.append("current_unit_not_power")
            return
        found.current_limit = power.entity_id
        found.current_control = CURRENT_CONTROL_POWER
        if power.disabled_by is not None:
            found.disabled_useful.append(power.entity_id)
        # Its rating bounds every write and its output power is its draw: offered to be enabled when disabled.
        for keys in (profile.rated_power_keys, profile.output_power_keys):
            sensor = matcher.first("sensor", keys) if keys else None
            if sensor is not None and sensor.disabled_by is not None:
                found.disabled_useful.append(sensor.entity_id)
        return
    if profile.easee_current:
        if found.control_path is not None:
            found.current_control = CURRENT_CONTROL_EASEE
            # The only read-back of the dynamic limit is this diagnostic sensor, disabled by default:
            # offered to be enabled (it gives confirmed writes), never required.
            limit = matcher.first("sensor", (EASEE_LIMIT_SENSOR_KEY,))
            if limit is not None and limit.disabled_by is not None:
                found.disabled_useful.append(limit.entity_id)
        return
    if not profile.current_keys:
        found.notes.append("no_current_control")
        return
    entry = matcher.first("number", profile.current_keys)
    above = device_above(device)
    if entry is None and profile.policy.installation_wide and above:
        # Zaptec: the limit sits on the Installation device above the charger.
        registry = er.async_get(hass)
        parent = [
            e
            for e in er.async_entries_for_device(registry, above, include_disabled_entities=True)
            if e.platform == profile.platform
        ]
        entry = EntityMatcher(hass, parent, profile).first("number", profile.current_keys)
    if entry is None:
        found.notes.append("no_current_number")
        return
    if not unit_is_amps(hass, entry):
        found.notes.append("current_unit_not_amps")
        return
    balancer = external_balancer(hass) if profile.policy.installation_wide else None
    if balancer is not None:
        # Two writers on one installation-wide field, the other one holding the fuse: start and stop only.
        found.balanced_by = balancer
        found.notes.append("external_balancer")
        return
    if profile.policy.installation_wide and not single_charger_installation(hass, entry.entity_id):
        # A limit that caps every charger of the installation is never used for one of several.
        found.notes.append("installation_shared")
        return
    found.current_limit = entry.entity_id
    found.current_control = CURRENT_CONTROL_NUMBER
    if entry.disabled_by is not None:
        found.disabled_useful.append(entry.entity_id)


def _is_energy_register(
    hass: HomeAssistant,
    entry: er.RegistryEntry,
    state_classes: tuple[str, ...] = ("total_increasing",),
    *,
    named: bool = False,
) -> bool:
    """Whether a sensor is a cumulative energy meter, by its device and state class.

    `named` is for a sensor the platform profile names as its lifetime register: its key already says
    what it is, so missing classes are no reason to refuse it (an integration whose charger was offline
    registers it without classes and without a state). A class that is there and says otherwise still
    refuses it.
    """
    state = hass.states.get(entry.entity_id)
    device_class = (state.attributes.get("device_class") if state else None) or entry.device_class or entry.original_device_class
    state_class = (state.attributes.get("state_class") if state else None) or (entry.capabilities or {}).get("state_class")
    if named:
        return device_class in (None, "energy") and (state_class is None or state_class in state_classes)
    return device_class == "energy" and state_class in state_classes


def _register_owner(profile: PlatformProfile, entry: er.RegistryEntry) -> str | None:
    """`register_owner` of a registry entry: `"lifetime"`, `"session"` or `None`."""
    return register_owner(profile, translation_key=entry.translation_key, unique_id=entry.unique_id)


def _detect_energy(hass: HomeAssistant, found: DetectedCharger, matcher: EntityMatcher) -> None:
    profile = matcher.profile
    # A sensor the profile names as excluded (a daily counter, one phase) is never a register of either kind.
    sensors = [
        e
        for e in matcher.entries
        if e.domain == "sensor" and _is_energy_register(hass, e) and _register_owner(profile, e) != "excluded"
    ]
    session_named = [
        e for e in matcher.find("sensor", profile.session_energy_keys) if _register_owner(profile, e) == "session"
    ]
    # A register the profile names may carry a state class the generic search would refuse (`total`).
    lifetime = next(
        (
            e
            for e in matcher.find("sensor", profile.energy_keys)
            if _register_owner(profile, e) == "lifetime"
            and _is_energy_register(hass, e, profile.energy_state_classes, named=True)
        ),
        None,
    )
    session = next((e for e in session_named if e in sensors), None)
    if lifetime is None and not profile.energy_power_keys:
        # Any other meter register on the device that is not a known session counter. An integration known to
        # have no lifetime register (its power is counted instead) has none to find.
        lifetime = next((e for e in sensors if e is not session and e not in session_named), None)
    if lifetime is not None:
        found.energy_register = lifetime.entity_id
        if lifetime.disabled_by is not None:
            found.disabled_useful.append(lifetime.entity_id)
    elif session is not None:
        found.session_energy_register = session.entity_id
        found.notes.append("energy_register_is_session")
    else:
        found.notes.append("no_energy_register")
    if lifetime is None:
        power = charger_power_sensor(hass, matcher)
        if power is not None:
            found.energy_power_entity = power.entity_id


def _is_device_key(hass: HomeAssistant, entry: er.RegistryEntry, keys: tuple[str, ...]) -> bool:
    """Whether the entity's unique id is exactly one of the device's identifiers and one of `keys`."""
    device = dr.async_get(hass).async_get(entry.device_id) if entry.device_id else None
    if device is None or not entry.unique_id:
        return False
    uid = entry.unique_id.lower()
    return any(
        uid == f"{str(identifier[1]).lower()}{separator}{key}"
        for identifier in device.identifiers
        if isinstance(identifier, tuple) and len(identifier) > 1
        for key in keys
        for separator in ("_", "-")
    )


def charger_power_sensor(hass: HomeAssistant, matcher: EntityMatcher) -> er.RegistryEntry | None:
    """The charger's own power sensor its profile counts energy from (`energy_power_keys`), or `None`: one that
    is enabled and measures power (device class `power`, by its state or, before it has one, its registry entry).
    A disabled one never reports, so it would count nothing while the plan said the count ends the charge."""
    profile = matcher.profile
    for entry in matcher.find("sensor", profile.energy_power_keys):
        if entry.disabled_by is not None:
            continue
        if profile.energy_power_exact and not _is_device_key(hass, entry, profile.energy_power_keys):
            continue
        state = hass.states.get(entry.entity_id)
        device_class = (
            (state.attributes.get("device_class") if state is not None else None)
            or entry.device_class
            or entry.original_device_class
        )
        if device_class == "power":
            return entry
    return None


def _detect_status(hass: HomeAssistant, found: DetectedCharger, matcher: EntityMatcher) -> None:
    profile = matcher.profile
    if not profile.status_keys or not profile.charging_values:
        return
    entry = matcher.first("sensor", profile.status_keys)
    if entry is None:
        found.notes.append("no_status_sensor")
        return
    found.charging_state = {
        "entity_id": entry.entity_id,
        "charging_values": list(profile.charging_values),
    }
    if entry.disabled_by is not None:
        found.disabled_useful.append(entry.entity_id)


def _detect_measured_current(hass: HomeAssistant, found: DetectedCharger, matcher: EntityMatcher) -> None:
    profile = matcher.profile
    if not profile.current_sensor_keys:
        return
    # A limit or a setting whose unique id only ends in the key (an installation's available current) is no reading.
    entries = [
        entry for key in profile.current_sensor_keys if (entry := matcher.first_reading(key)) is not None
    ]
    # Measurements of another quantity that happen to share a key are refused by unit.
    usable = [entry for entry in entries if is_current_sensor(hass, entry)]
    for entry in usable[:_PHASE_LIMIT]:
        found.current_entities.append(entry.entity_id)
        if entry.disabled_by is not None:
            found.disabled_useful.append(entry.entity_id)
    if not usable:
        found.notes.append("no_measured_current")


def lifetime_energy_register(hass: HomeAssistant, device_id: str | None) -> str | None:
    """The device's lifetime energy register as detection finds it, or `None` (a per-session register is
    never this answer: it is offered only knowingly, in the flow). Reads the registries and states only.
    """
    if not device_id:
        return None
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        return None
    all_entries = er.async_entries_for_device(er.async_get(hass), device_id, include_disabled_entities=True)
    profile = profile_for(_device_platform(hass, device, all_entries))
    if profile is None or profile.role != ROLE_CHARGER:
        return None
    entries = [entry for entry in all_entries if entry.platform == profile.platform]
    found = DetectedCharger(device_id=device_id, device_name="", platform=profile.platform, role=profile.role)
    _detect_energy(hass, found, EntityMatcher(hass, entries, profile))
    return found.energy_register


def charger_power_for_energy(hass: HomeAssistant, device_id: str | None) -> str | None:
    """The power sensor of the device's own integration that its energy is counted from when the integration has
    no lifetime register (`PlatformProfile.energy_power_keys`), or `None`. Reads the registries and states only.
    """
    if not device_id:
        return None
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        return None
    all_entries = er.async_entries_for_device(er.async_get(hass), device_id, include_disabled_entities=True)
    profile = profile_for(_device_platform(hass, device, all_entries))
    if profile is None or profile.role != ROLE_CHARGER or not profile.energy_power_keys:
        return None
    entries = [entry for entry in all_entries if entry.platform == profile.platform]
    power = charger_power_sensor(hass, EntityMatcher(hass, entries, profile))
    return None if power is None else power.entity_id


def detect_charger(hass: HomeAssistant, device_id: str) -> DetectedCharger | None:
    """Everything detection can say about one device, or `None` if the device is unknown."""
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        return None
    registry = er.async_get(hass)
    all_entries = er.async_entries_for_device(registry, device_id, include_disabled_entities=True)
    platform = _device_platform(hass, device, all_entries)
    profile = profile_for(platform)
    name = device.name_by_user or device.name or device_id
    found = DetectedCharger(device_id=device_id, device_name=name, platform=platform, role=None)
    if profile is None:
        found.notes.append("platform_not_known")
        return found
    if not is_charger_device(profile, all_entries):
        # Another device of a platform that also has chargers (a Sigenergy inverter or battery, a Zaptec installation).
        found.notes.append("not_a_charger_device")
        return found
    found.role = profile.role
    if profile.role == ROLE_EXTERNAL_CONTROLLER:
        found.external_controller = True
        return found
    if profile.role != ROLE_CHARGER:
        return found
    # One integration only: the charger's twin on another integration is not this device's control.
    entries = [entry for entry in all_entries if entry.platform == profile.platform]
    matcher = EntityMatcher(hass, entries, profile)
    _detect_start_stop(hass, found, matcher, device)
    # The rest is the control's own connector's on a charge point with several (`EntityMatcher.scope`).
    matcher.scope = control_scope(hass, found.charge_control, profile)
    if profile.start_stop_since and not found.found_control:
        # An older Home Assistant whose integration has no start/stop entity yet: read only, as before it had.
        return DetectedCharger(
            device_id=device_id, device_name=name, platform=platform, role=ROLE_MEASUREMENT_ONLY, notes=found.notes
        )
    _detect_current(hass, found, matcher, device)
    _detect_energy(hass, found, matcher)
    _detect_status(hass, found, matcher)
    _detect_measured_current(hass, found, matcher)
    # The charger's own solar mode found with its control is SpotNav's to hand the sun to, no conflict at the add.
    found.conflicts = own_mode_conflicts(
        hass, matcher.entries, profile, own_solar=bool((found.control_path or {}).get("own_solar_option"))
    )
    if external_controller_entries(hass):
        # evcc or openWB is installed: it may own this charger. Say so, but still suggest.
        found.external_installed = True
    found.disabled_useful = list(dict.fromkeys(found.disabled_useful))
    found.controllers = other_controllers(hass, charge_control=found.charge_control, device_id=device_id)
    return found
