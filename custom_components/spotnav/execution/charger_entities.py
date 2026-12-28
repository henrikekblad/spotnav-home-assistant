"""Reading a charger's entities from the registry, by platform and key.

Shared by the detected-charger config flow (`config_flow/charger_detection.py`) and the entity
configuration (`api/entity_fields.py`), which must agree on which entity is which and on which of
the charger's own modes is on. Nothing here writes anything: `charger_conflicts` only names the one
write that would end a conflict, and `api/own_mode.py` makes it when a person asks.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Final

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ..const import CONF_CHARGE_CONTROL
from .charger_profiles import (
    entity_matches_keys,
    OwnModeRule,
    PATH_EASEE,
    PATH_SELECT,
    PATH_SWITCH,
    PlatformProfile,
    profile_for,
    register_owner,
)
from ..site.site_detection import SETTING_WORDS

#: The label of a charger's own enable switch that is off (`conflict.kind == "disabled"`).
DISABLED_LABEL: Final = "enabled"
CONFLICT_OWN_MODE: Final = "own_mode"
CONFLICT_DISABLED: Final = "disabled"
#: The charger's own setting lets a charge on its own solar regulation take part of its power from the grid, on a
#: site with an import target (`own_solar_grid_share`): a line in the charger's settings, never a status line.
CONFLICT_GRID_SHARE: Final = "own_solar_grid_share"
_AMPERE_UNITS: Final = ("a", "amp", "amps", "ampere", "amperes", "ma")


@dataclass(frozen=True, slots=True)
class OwnModeConflict:
    """One of the charger's own controllers that is on and would fight SpotNav's."""

    entity_id: str
    label: str
    state: str


@dataclass(frozen=True, slots=True)
class FixableConflict:
    """One of the charger's own settings that works against SpotNav now (`kind` is `CONFLICT_OWN_MODE` or
    `CONFLICT_DISABLED`), and the value the one write that ends it sets: a select's option as the entity
    offers it, `off` or `on` for a switch. `value` is `None` where no single safe value can be told.
    """

    kind: str
    entity_id: str
    label: str
    state: str
    value: str | None


def charger_device_id(hass: HomeAssistant, charger_entry_id: str) -> str | None:
    """The Home Assistant device backing a charger's charge-control entity, if resolvable; used only
    to scope discovery to that charger's device (see vehicles/discovery.py).
    """
    charger_entry = hass.config_entries.async_get_entry(charger_entry_id)
    if charger_entry is None:
        return None
    charge_control = charger_entry.data.get(CONF_CHARGE_CONTROL)
    if not charge_control:
        return None
    registry = er.async_get(hass)
    entity_entry = registry.async_get(charge_control)
    return entity_entry.device_id if entity_entry else None


def charge_control_of(hass: HomeAssistant, charger_entry_id: str) -> str | None:
    """The charger entry's charge-control entity id, or `None`."""
    charger_entry = hass.config_entries.async_get_entry(charger_entry_id)
    value = None if charger_entry is None else charger_entry.data.get(CONF_CHARGE_CONTROL)
    return value if isinstance(value, str) and value else None


def unit_is_amps(hass: HomeAssistant, entry: er.RegistryEntry) -> bool:
    """Whether a number or sensor measures amperes (A or mA). An entity with no state yet (disabled,
    not loaded) is taken from its registry unit, and with neither is not assumed to.
    """
    state = hass.states.get(entry.entity_id)
    unit = state.attributes.get("unit_of_measurement") if state is not None else None
    unit = unit or entry.unit_of_measurement
    return bool(unit) and str(unit).strip().lower() in _AMPERE_UNITS


def is_current_sensor(hass: HomeAssistant, entry: er.RegistryEntry) -> bool:
    """A current sensor by unit, or by device class when it has not loaded (disabled by default), or,
    for the few integrations that state neither (alfen_modbus, legacy go-e), by its key alone.
    """
    if unit_is_amps(hass, entry):
        return True
    device_class = entry.device_class or entry.original_device_class
    if device_class == "current":
        return True
    state = hass.states.get(entry.entity_id)
    stated = state.attributes.get("unit_of_measurement") if state is not None else None
    return not (stated or entry.unit_of_measurement or device_class)


def is_setting_sensor(entry: er.RegistryEntry, key: str) -> bool:
    """Whether a sensor that matched a measured-current `key` by the tail of its unique id is a limit or a setting,
    not a reading: the word before the key, or a word of its own translation key, is one of `SETTING_WORDS`. A Zaptec
    installation's `<id>_available_current_phase1` (the current the installation may use, a constant) ends in the
    charger's `current_phase1`, and stored as the charger's measured current it would say a draw that is not there.
    A sensor whose translation key is the key itself is the reading the profile names."""
    wanted = key.lower()
    translation_key = (entry.translation_key or "").lower()
    if translation_key == wanted:
        return False
    words = set(re.split(r"[^a-z0-9]+", translation_key))
    uid = (entry.unique_id or "").lower()
    if uid.endswith(wanted):
        before = re.split(r"[^a-z0-9]+", uid[: len(uid) - len(wanted)].rstrip("_-.:"))
        words.add(before[-1])
    return bool(words & SETTING_WORDS)


def state_text(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN, ""):
        return None
    return str(state.state).strip().lower()


def _profile_keys(profile: PlatformProfile) -> tuple[str, ...]:
    """Every key the profile names for the charge control and the charger's own readings: what a control entity's
    unique id ends in (`unique_id_scope`)."""
    keys: list[str] = []
    rule = profile.start_stop
    if rule is not None:
        for name in ("keys", "start_keys", "stop_keys"):
            keys.extend(getattr(rule, name, None) or ())
    keys.extend(profile.status_keys)
    keys.extend(profile.current_keys)
    return tuple(dict.fromkeys(key.lower() for key in keys if key))


def unique_id_scope(unique_id: str | None, profile: PlatformProfile) -> str | None:
    """The part of a control entity's unique id before its key (`chargeamps_<cp>_1_` of `chargeamps_<cp>_1_enable`),
    lower-case, or `None` when no key of the profile is its tail. A charge point with several connectors gives each
    connector's entities their own such part, so it tells which connector the charger is (`EntityMatcher.scope`)."""
    if not unique_id or profile.key_first:
        return None
    uid = unique_id.lower()
    for key in sorted(_profile_keys(profile), key=len, reverse=True):
        for separator in ("_", "-", ".", ":"):
            tail = f"{separator}{key}"
            if uid.endswith(tail) and len(uid) > len(tail):
                return uid[: len(uid) - len(key)]
    return None


def control_scope(hass: HomeAssistant, charge_control: str | None, profile: PlatformProfile) -> str | None:
    """`unique_id_scope` of the charger's charge-control entity, or `None` without one."""
    if not charge_control:
        return None
    entry = er.async_get(hass).async_get(charge_control)
    return None if entry is None else unique_id_scope(entry.unique_id, profile)


class EntityMatcher:
    """The device's own-integration entities, searchable by domain and keys.

    `scope`: the unique-id part of the charger's charge control before its key (`unique_id_scope`). An entity that
    shares it comes first: on a charge point with several connectors (a Charge Amps HALO's Type 2 and socket, an
    Aura's two cables) each has its own current sensors, status and limit, and only the control's own connector's
    are this charger's. Others still match, after them, for an integration that keys them otherwise.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entries: list[er.RegistryEntry],
        profile: PlatformProfile,
        scope: str | None = None,
    ) -> None:
        self.hass = hass
        self.entries = entries
        self.profile = profile
        self.scope = scope

    def _out_of_scope(self, entry: er.RegistryEntry) -> int:
        if not self.scope:
            return 0
        return 0 if (entry.unique_id or "").lower().startswith(self.scope) else 1

    def find(self, domain: str, keys: tuple[str, ...]) -> list[er.RegistryEntry]:
        """Matching entries, the control's own connector's first (`scope`), then enabled ones first, each group in
        the order of `keys`."""
        found: list[tuple[int, int, int, er.RegistryEntry]] = []
        for entry in self.entries:
            if entry.domain != domain:
                continue
            for rank, key in enumerate(keys):
                if entity_matches_keys(
                    translation_key=entry.translation_key,
                    unique_id=entry.unique_id,
                    keys=(key,),
                    key_first=self.profile.key_first,
                ):
                    found.append((self._out_of_scope(entry), 0 if entry.disabled_by is None else 1, rank, entry))
                    break
        found.sort(key=lambda item: (item[0], item[1], item[2]))
        return [entry for _, _, _, entry in found]

    def first(self, domain: str, keys: tuple[str, ...]) -> er.RegistryEntry | None:
        matches = self.find(domain, keys)
        return matches[0] if matches else None

    def first_reading(self, key: str) -> er.RegistryEntry | None:
        """`first` of the sensors of one measured-current key, never a limit or a setting that only ends in the key
        (`is_setting_sensor`)."""
        return next((entry for entry in self.find("sensor", (key,)) if not is_setting_sensor(entry, key)), None)

    def first_connector(self, domain: str, keys: tuple[str, ...]) -> er.RegistryEntry | None:
        """`first`, but of a charge point's lowest-numbered connector where its matches are on numbered connectors:
        the charge control detection suggests. A HALO's connector 1 is its Type 2 cable, 2 the socket that charges no
        car; registration order says nothing about which comes first. Enabled ones still before disabled ones, and
        matches not all on numbered connectors keep `first`'s order."""
        matches = self.find(domain, keys)
        if len(matches) < 2:
            return matches[0] if matches else None
        numbers = [connector_number(entry.unique_id, self.profile) for entry in matches]
        if any(number is None for number in numbers) or len(set(numbers)) < 2:
            return matches[0]
        ranked = sorted(
            range(len(matches)),
            key=lambda i: (0 if matches[i].disabled_by is None else 1, numbers[i], i),
        )
        return matches[ranked[0]]


def connector_number(unique_id: str | None, profile: PlatformProfile) -> int | None:
    """The connector number a control entity's unique id ends its scope with (`1` of `chargeamps_<cp>_1_enable`), or
    `None` (`unique_id_scope`)."""
    scope = unique_id_scope(unique_id, profile)
    match = None if scope is None else re.search(r"(?:^|[_\-.:])(\d{1,2})[_\-.:]$", scope)
    return None if match is None else int(match.group(1))


def option_for(options: list[str], wanted: tuple[str, ...]) -> str | None:
    """The entity's option that `wanted` names, the first of `wanted` that it offers (so a profile can
    prefer `pause` to `off`), matched lower-case.
    """
    by_name = {option.strip().lower(): option for option in reversed(options)}
    for name in wanted:
        if name in by_name:
            return by_name[name]
    return None


def own_mode_conflicts(
    hass: HomeAssistant, entries: list[er.RegistryEntry], profile: PlatformProfile, *, own_solar: bool = False
) -> list[OwnModeConflict]:
    """The charger's own smart, solar and load-balancing modes that are on right now.

    An entity is a conflict while it reads anything but one of the rule's inactive values (or, for a rule with
    active values, one of those); one that cannot be read is not (nothing is claimed from silence).
    """
    matcher = EntityMatcher(hass, entries, profile)
    return [
        OwnModeConflict(found[0], rule.label, found[1])
        for rule, found in _active_rules(hass, matcher, profile, own_solar=own_solar)
    ]


def fix_value(hass: HomeAssistant, entity_id: str, rule: OwnModeRule) -> str | None:
    """The value that ends `rule`'s conflict on `entity_id`, or `None` when no single safe one exists.

    A select: the one inactive option the entity offers, as it offers it; none or several of them (a
    schedule's "always on" and "always off" are both inactive and mean opposite things) is no fix. A
    switch: `off`, where off is the rule's only inactive value.
    """
    if rule.domain == "switch":
        return "off" if rule.inactive_values == ("off",) else None
    if rule.domain != "select":
        return None
    state = hass.states.get(entity_id)
    options = state.attributes.get("options") if state is not None else None
    if not isinstance(options, list):
        return None
    offered = [
        option for option in options if isinstance(option, str) and option.strip().lower() in rule.inactive_values
    ]
    return offered[0] if len(offered) == 1 else None


def charger_conflicts(
    hass: HomeAssistant, charge_control: str, platform: str | None, *, own_solar: bool = False
) -> list[FixableConflict]:
    """The charger's own modes that are on and its own enable switch when it is off, each with the value
    that ends it (`fix_value`; `on` for the enable switch). Only entities of the charger's own device
    and integration that a profile rule names are ever listed.
    """
    profile = profile_for(platform)
    if profile is None:
        return []
    entries = charger_entries(hass, charge_control, profile)
    matcher = EntityMatcher(hass, entries, profile)
    found = [
        FixableConflict(CONFLICT_OWN_MODE, entity_id, rule.label, text, fix_value(hass, entity_id, rule))
        for rule, (entity_id, text) in _active_rules(hass, matcher, profile, own_solar=own_solar)
    ]
    found.extend(
        FixableConflict(CONFLICT_DISABLED, item.entity_id, item.label, item.state, "on")
        for item in disabled_switches(hass, entries, profile)
    )
    return found


def boosts_on_own_solar(hass: HomeAssistant, charge_control: str, platform: str | None) -> bool:
    """Whether the charger, on its own solar regulation, runs a mode of its own that takes the grid (a zappi's boost
    timer in Eco+: a rule that is `only_on_own_solar` is on). A charge it begins then is its own, not the sun's."""
    profile = profile_for(platform)
    if profile is None:
        return False
    matcher = EntityMatcher(hass, charger_entries(hass, charge_control, profile), profile)
    return any(rule.only_on_own_solar for rule, _found in _active_rules(hass, matcher, profile, own_solar=True))


def full_on_own_solar(hass: HomeAssistant, charge_control: str, platform: str | None) -> bool:
    """Whether the charger says the car is full, by what its profile names for it on its own solar regulation
    (`PlatformProfile.own_solar_full`: a zappi's status Completed). Nothing is claimed from a status that cannot be
    read, nor for a charger whose profile names none."""
    profile = profile_for(platform)
    if profile is None or profile.own_solar_full is None:
        return False
    matcher = EntityMatcher(hass, charger_entries(hass, charge_control, profile), profile)
    return _rule_match(hass, matcher, profile.own_solar_full) is not None


def session_register_at_plug_in(hass: HomeAssistant, charge_control: str, platform: str | None) -> str | None:
    """The charger's per-session energy register, where its profile says that register falls back to zero at a plug-in
    only (`PlatformProfile.session_register_falls_at_plug_in_only`: a zappi's `charge_added`): the entity of the
    charger's own device and integration, found from its charge control, so a charger added before this was read
    needs nothing stored. `None` for any other charger, and where the entity is not there or is disabled."""
    profile = profile_for(platform)
    if profile is None or not profile.session_register_falls_at_plug_in_only:
        return None
    matcher = EntityMatcher(
        hass, charger_entries(hass, charge_control, profile), profile, control_scope(hass, charge_control, profile)
    )
    entry = next(
        (
            candidate
            for candidate in matcher.find("sensor", profile.session_energy_keys)
            if register_owner(profile, translation_key=candidate.translation_key, unique_id=candidate.unique_id)
            == "session"
        ),
        None,
    )
    return None if entry is None or entry.disabled_by is not None else entry.entity_id


def disabled_switches(
    hass: HomeAssistant, entries: list[er.RegistryEntry], profile: PlatformProfile
) -> list[OwnModeConflict]:
    """The charger's own "enabled" switch when it is off: the charger cannot start while it is, and
    SpotNav neither uses nor writes it. One that is unreadable or disabled in the registry is not
    reported (nothing is claimed from silence).
    """
    if not profile.enable_switch_keys:
        return []
    entry = EntityMatcher(hass, entries, profile).first("switch", profile.enable_switch_keys)
    if entry is None or entry.disabled_by is not None:
        return []
    text = state_text(hass, entry.entity_id)
    if text is None or text not in profile.enable_switch_off_values:
        return []
    return [OwnModeConflict(entry.entity_id, DISABLED_LABEL, text)]


def own_solar_grid_share(
    hass: HomeAssistant, entries: list[er.RegistryEntry], profile: PlatformProfile
) -> OwnModeConflict | None:
    """The charger's own setting that lets a charge on its own solar regulation take part of its power from the grid
    (a zappi's Minimum Green Level below 100 %): its entity, the charger's word for it, and the share that is surplus,
    in percent, as its state. `None` at 100 %, and where it is not there or cannot be read (nothing is claimed from
    silence)."""
    if not profile.own_solar_share_keys:
        return None
    entry = EntityMatcher(hass, entries, profile).first("number", profile.own_solar_share_keys)
    if entry is None or entry.disabled_by is not None:
        return None
    text = state_text(hass, entry.entity_id)
    try:
        share = float(text) if text is not None else None
    except ValueError:
        return None
    if share is None or not math.isfinite(share) or not 0 <= share < 100:
        return None
    return OwnModeConflict(entry.entity_id, profile.own_solar_share_label, f"{share:g}")


def charger_entries(hass: HomeAssistant, charge_control: str, profile: PlatformProfile) -> list[er.RegistryEntry]:
    """The registry entries of the charger's device that belong to the profile's integration, found
    from its charge-control entity; empty when the entity or its device is unknown.
    """
    registry = er.async_get(hass)
    control = registry.async_get(charge_control)
    if control is None or control.device_id is None:
        return []
    return [
        candidate
        for candidate in er.async_entries_for_device(registry, control.device_id)
        if candidate.platform == profile.platform
    ]


def charger_is_disabled(hass: HomeAssistant, charge_control: str, platform: str | None) -> bool:
    """Whether the charger's own enable switch is off (see `disabled_switches`)."""
    profile = profile_for(platform)
    if profile is None or not profile.enable_switch_keys:
        return False
    return bool(disabled_switches(hass, charger_entries(hass, charge_control, profile), profile))


def _active_rules(
    hass: HomeAssistant, matcher: EntityMatcher, profile: PlatformProfile, *, own_solar: bool = False
) -> list[tuple[OwnModeRule, tuple[str, str]]]:
    """Each of the profile's rules that is on now, with its entity and that entity's state. `own_solar`: the sun is
    handed to the charger's own solar regulation, which a rule may be only for (`OwnModeRule.only_on_own_solar`)."""
    found: list[tuple[OwnModeRule, tuple[str, str]]] = []
    for rule in profile.own_modes:
        if rule.only_on_own_solar and not (own_solar and _on_own_solar(hass, matcher, profile)):
            continue
        match = _rule_match(hass, matcher, rule)
        if match is None:
            continue
        if own_solar and match[1] in rule.own_solar_values:
            # The charger's own solar mode, SpotNav's for it now (a Peblar's smart charging on Pure solar).
            continue
        if rule.only_on_own_solar and not _read_since_own_solar(hass, matcher, profile, match[0]):
            # What the entity says is from before the control went to the charger's own solar mode (a zappi left on
            # Boosting by the Fast charge it was just taken out of, until its next report): it says nothing of that
            # mode yet.
            continue
        found.append((rule, match))
    return found


def _rule_match(hass: HomeAssistant, matcher: EntityMatcher, rule: OwnModeRule) -> tuple[str, str] | None:
    entry = next(
        (
            candidate
            for candidate in matcher.find(rule.domain, rule.keys)
            if not any(token in (candidate.unique_id or "").lower() for token in rule.exclude)
        ),
        None,
    )
    if entry is None or entry.disabled_by is not None:
        return None
    text = state_text(hass, entry.entity_id)
    if text is None:
        return None
    if rule.active_values:
        return (entry.entity_id, text) if text in rule.active_values else None
    if text in rule.inactive_values:
        return None
    return entry.entity_id, text


def _on_own_solar(hass: HomeAssistant, matcher: EntityMatcher, profile: PlatformProfile) -> bool:
    """Whether the charger's control reads its own solar regulation now (a zappi's Eco+)."""
    rule = profile.start_stop
    if rule is None or not rule.own_solar_options:
        return False
    entry = matcher.first("select", _own_solar_select_keys(profile))
    text = None if entry is None else state_text(hass, entry.entity_id)
    return text is not None and text in rule.own_solar_options


def _own_solar_select_keys(profile: PlatformProfile) -> tuple[str, ...]:
    """The keys of the select that carries the charger's own solar mode: its own mode select beside a switch (a
    Peblar's smart charging), else the charge control select itself (a zappi's charge mode)."""
    rule = profile.start_stop
    if rule is None:
        return ()
    return rule.own_solar_select_keys or rule.keys


def _read_since_own_solar(hass: HomeAssistant, matcher: EntityMatcher, profile: PlatformProfile, entity_id: str) -> bool:
    """Whether `entity_id` was reported since the charger's control last changed (to its own solar mode): a state
    older than that was read under another mode. Where either cannot be read, nothing is held against it."""
    rule = profile.start_stop
    control = None if rule is None else matcher.first("select", _own_solar_select_keys(profile))
    control_state = None if control is None else hass.states.get(control.entity_id)
    state = hass.states.get(entity_id)
    if control_state is None or state is None:
        return True
    return state.last_reported >= control_state.last_changed


#: Option names that, on a select the platform is not known for, unambiguously start or stop a charge.
_GENERIC_START_OPTIONS: Final = ("charge", "start", "active", "fast", "always_on", "max_charge")
_GENERIC_STOP_OPTIONS: Final = (
    "stop",
    "stopped",
    "off",
    "paused",
    "disabled",
    "always_off",
    "dont_charge",
    "don't charge",
)


def path_primary_entity(path: dict[str, Any] | None) -> str | None:
    """The entity a stored control path is identified by (`charge_control`), or `None` (Easee)."""
    if not path:
        return None
    return path.get("entity_id") or path.get("start_entity_id") or None


def control_path_for_entity(
    hass: HomeAssistant,
    charge_control: str,
    *,
    detected_path: dict[str, Any] | None,
    charge_control_is_identity: bool = False,
) -> dict[str, Any] | None:
    """The control path a chosen charge-control entity means, or `None` when it cannot be told.

    The detected path is kept when the person kept the entity it was found for (an Easee path, which
    has no entity of its own, is kept when `charge_control_is_identity`). Otherwise the entity's
    domain decides: a switch is a switch, a select whose options name a start and a stop
    unambiguously is a select; a button alone or a sensor says nothing about how to start a charge.
    """
    if detected_path is not None:
        if detected_path.get("kind") == PATH_EASEE:
            return detected_path if charge_control_is_identity else None
        if path_primary_entity(detected_path) == charge_control:
            return detected_path
    domain = charge_control.partition(".")[0]
    if domain == "switch":
        return {"kind": PATH_SWITCH, "entity_id": charge_control, "inverted": False}
    if domain == "select":
        state = hass.states.get(charge_control)
        options = [str(o) for o in (state.attributes.get("options") or [])] if state is not None else []
        start = option_for(options, _GENERIC_START_OPTIONS)
        stop = option_for(options, _GENERIC_STOP_OPTIONS)
        if start is not None and stop is not None:
            return {"kind": PATH_SELECT, "entity_id": charge_control, "start_option": start, "stop_option": stop}
    return None


#: The charge control entity no longer exists (removed, or renamed without SpotNav following).
CONTROL_MISSING = "control_missing"
#: The charge control entity is disabled in the entity registry.
CONTROL_DISABLED = "control_disabled"
#: The charge control entity has been unavailable for `CONTROL_UNAVAILABLE_S` (its integration is down, or lost the
#: charger): SpotNav can neither start nor stop it.
CONTROL_UNAVAILABLE = "control_unavailable"
#: How long the charge control must have been unavailable before it is told; a reload or a short cloud outage is not.
CONTROL_UNAVAILABLE_S: Final = 30 * 60.0


def charge_control_problem(hass: HomeAssistant, charge_control: str, *, at_rest: bool = False) -> str | None:
    """Why the charge control cannot work at all: `CONTROL_DISABLED` when its registry entry is
    disabled, `CONTROL_MISSING` when it has no state at all, `CONTROL_UNAVAILABLE` when it has been unavailable for
    `CONTROL_UNAVAILABLE_S`; `None` when it is there, even if unavailable for a shorter while. Judged only once Home
    Assistant is running, since before that a loading integration has not written its states.

    `at_rest`: the charger's own status reads no car, or a car that takes no more (`ChargerAdapter.control_at_rest`).
    A control unavailable meanwhile is no fault: some integrations take it away while no command is valid (Zaptec's
    switch with no car), and nothing is to start or stop. It is one again as soon as the status says a car is there to
    charge, or cannot be read.
    """
    registry_entry = er.async_get(hass).async_get(charge_control)
    if registry_entry is not None and registry_entry.disabled_by is not None:
        return CONTROL_DISABLED
    if hass.state is not CoreState.running:
        return None
    state = hass.states.get(charge_control)
    if state is None:
        return CONTROL_MISSING
    if (
        state.state == STATE_UNAVAILABLE
        and not at_rest
        and (dt_util.utcnow() - state.last_changed).total_seconds() >= CONTROL_UNAVAILABLE_S
    ):
        return CONTROL_UNAVAILABLE
    return None
