"""The integration releases a battery's control is known to misbehave on, and the release that fixed it.

A battery integration's version is read from Home Assistant's loaded integration (`control/report.py`). A version in a
known bad range is flagged (`version_flag`): the card's checklist names the release to update to (`NEED_UPDATE`), the
diagnostics and the tester's report carry the flag. Where the bad range breaks the control itself (`blocks`), control
runs as shadow only until the integration is updated (`NEED_TOO_OLD`); reading the battery is never held back. A
version that cannot be read or parsed flags nothing.

A setting in the integration's own options (its Configure dialog) can break the control too: `setting_flags` reads the
config entry of the plant's control entities (`control/report.py`) and flags each such setting with the value to set
(`NEED_SETTING`). A setting flag always blocks (shadow only, no hardware test, no test action) until it is changed;
reading the battery is never held back. Only an integration in `SETTING_CHECKS` is read.

Each floor comes from the integration's own issues and releases (`plans/research_similar/hw_quirks_2026-11-28.md`).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

#: The checklist's code where the integration should be updated, control unaffected: `integration_update:<domain>:<min>`.
NEED_UPDATE: Final = "integration_update"
#: The checklist's code where control waits for the update (shadow only): `integration_too_old:<domain>:<min>`.
NEED_TOO_OLD: Final = "integration_too_old"
#: The checklist's code where a setting of the integration's own keeps control waiting (shadow only), with the
#: integration and the setting's key in its options: `integration_setting:<domain>:<setting>`.
NEED_SETTING: Final = "integration_setting"


@dataclass(frozen=True, slots=True)
class VersionFloor:
    """A battery integration's known bad releases: from `bad_from` (`None`: every older one) up to, not including,
    `minimum`, the release that fixed it."""

    domain: str
    minimum: str
    #: Control runs as shadow only on a bad release (the control's own entities break); `False`: flagged only.
    blocks: bool
    bad_from: str | None = None
    #: Why, for the log and the docs.
    note: str = ""


FLOORS: Final[tuple[VersionFloor, ...]] = (
    VersionFloor(
        "solax_modbus", "2026.11.04", blocks=False,
        note="2026.10.2..2026.11.03 broke remote control modes 1-7 with AC-coupled solar on Meter 2 (#2494); "
        "2026.11.04's No Discharge can import the sun's power (#2510), which the hold's grid guard hands back.",
    ),
    VersionFloor(
        "huawei_solar", "2.3.4", blocks=True, bad_from="2.2.0",
        note="2.2.0..2.3.3: on some inverter firmwares the config read fails (register 47842 rejected) and every "
        "setting goes unavailable, among them the maximum charging and discharging power a hold and its hand-back "
        "write (wlcrs/huawei_solar#1495, #1493; fixed in 2.3.4).",
    ),
    VersionFloor(
        "sigen", "2.0.4", blocks=False,
        note="Before 2.0.4 writes after a router restart timed out silently for about ten minutes; 2.0.4 recycles a "
        "dead link on a write timeout and expires queued commands after 10 s (TypQxQ/Sigenergy-Local-Modbus#526). "
        "Every write is read back, so control goes on.",
    ),
    VersionFloor(
        "solis_modbus", "4.6.0", blocks=True,
        note="Before 4.6.0 Battery Power Net applies the sign twice on firmware that reports 33149/50 signed "
        "(S6-EH3P...-H): a discharge reads as a charge (Pho3niX90/solis_modbus#578). Which firmware does is not "
        "readable, so every older release blocks control (shadow only): the recipe is field-tested, with no hardware "
        "test on each plant, so the direction must be right. A second battery's Combined Power (4.6.0) is read first.",
    ),
    VersionFloor(
        "alphaess_modbus", "1.17.1", blocks=True,
        note="The recipe relies on Generic Dispatch with its duration and auto-off timer and on the Dispatch Mode "
        "select keeping the option before its register write, as read in 1.17.1. The recipe is field-tested on "
        "1.17.1, with no hardware test on each plant, so every older release blocks control (shadow only).",
    ),
    VersionFloor(
        "ef_powerocean_tcpmodbus", "2.14.4", blocks=True,
        note="The recipe was field-tested on 2.14.4: control kept available on an idle link and every reading "
        "written on each poll (2.14.3), and mode 7 named `following_setpoint`. With no hardware test on each plant, "
        "every older release blocks control (shadow only).",
    ),
)


@dataclass(frozen=True, slots=True)
class VersionFlag:
    """A loaded integration's version in a known bad range."""

    domain: str
    version: str
    minimum: str
    blocks: bool

    @property
    def need(self) -> str:
        """The checklist's code (`NEED_TOO_OLD` or `NEED_UPDATE`) with the domain and the release to update to."""
        return f"{NEED_TOO_OLD if self.blocks else NEED_UPDATE}:{self.domain}:{self.minimum}"

    def as_dict(self) -> dict[str, str | bool]:
        return {"domain": self.domain, "version": self.version, "minimum": self.minimum, "blocks": self.blocks}


_RELEASE = re.compile(r"v?(\d+(?:\.\d+)*)(.*)")


def parse(version: str | None) -> tuple[tuple[int, ...], bool] | None:
    """A version's numbers and whether it is a pre-release (`2.0.4b2`: `((2, 0, 4), True)`); `None` when it does not
    start with a number. Trailing zeros are dropped, so `2026.11.04` and `2026.11.4` compare equal."""
    if not version:
        return None
    match = _RELEASE.fullmatch(version.strip())
    if match is None:
        return None
    numbers = [int(part) for part in match.group(1).split(".")]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers), bool(match.group(2).strip(" .-+"))


def below(version: str, floor: str) -> bool | None:
    """Whether `version` is older than `floor` (a pre-release of the floor counts as older); `None` when either does
    not parse."""
    ours, theirs = parse(version), parse(floor)
    if ours is None or theirs is None:
        return None
    if ours[0] != theirs[0]:
        return ours[0] < theirs[0]
    return ours[1] and not theirs[1]


def unverifiable_flag(
    domain: str | None, version: str | None, floors: tuple[VersionFloor, ...] | None = None
) -> VersionFlag | None:
    """A blocking flag where a blocking floor (`VersionFloor.blocks`) names `domain` and its loaded version is missing
    or does not parse (not loaded yet, a git or dev install): the floor cannot be checked, so it holds (fail closed).
    The caller asks only for a field-tested recipe, where the floor is the only guard; `None` otherwise."""
    if not domain or parse(version) is not None:
        return None
    for floor in FLOORS if floors is None else floors:
        if floor.domain == domain and floor.blocks:
            return VersionFlag(domain, version or "unknown", floor.minimum, True)
    return None


def version_flag(
    domain: str | None, version: str | None, floors: tuple[VersionFloor, ...] | None = None
) -> VersionFlag | None:
    """The flag for a loaded integration's version (`None`: in no known bad range, or not readable); `floors`:
    `FLOORS`."""
    if not domain or not version:
        return None
    for floor in FLOORS if floors is None else floors:
        if floor.domain != domain or below(version, floor.minimum) is not True:
            continue
        if floor.bad_from is not None and below(version, floor.bad_from) is not False:
            continue
        return VersionFlag(domain, version, floor.minimum, floor.blocks)
    return None


# ---- the integration's own settings


@dataclass(frozen=True, slots=True)
class SettingFlag:
    """A setting in the battery integration's options that breaks the control: shadow only until it is changed."""

    domain: str
    #: The setting's key in the integration's options.
    setting: str
    #: The value read (the integration's default where none is stored), as text.
    value: str
    blocks: bool = True

    @property
    def need(self) -> str:
        """The checklist's code (`NEED_SETTING`) with the integration and the setting: the card says what to set."""
        return f"{NEED_SETTING}:{self.domain}:{self.setting}"

    def as_dict(self) -> dict[str, str | bool]:
        return {"domain": self.domain, "setting": self.setting, "value": self.value, "blocks": self.blocks}


#: EcoFlow PowerOcean's control integration (MaxGrmm/EF-PowerOcean-TcpModbus).
ECOFLOW_DOMAIN: Final = "ef_powerocean_tcpmodbus"
#: Its Battery Hold (`battery_hold`): `native` blocks the battery with the inverter's battery power switch (40534
#: bits 8-9), `emulated` writes a +1 W setpoint. Native is confirmed on the PowerOcean Plus only: a plain PowerOcean
#: (firmware 5.2.38.81, hardware test 2026-12-21) ignored it and kept discharging about 1.4 kW. And the inverter keeps
#: a native hold when Home Assistant stops ("the battery stays at 0 W until the integration runs again"): no dead-man,
#: which the recipe (`commands.ECOFLOW_CONTROL`) relies on. The emulated hold ends with the heartbeat's window.
ECOFLOW_HOLD_KEY: Final = "battery_hold"
ECOFLOW_HOLD_OK: Final = "emulated"
#: Its Poll Interval (`scan_interval`, s, 2-30, default 5). Up to 2.14.2 the inverter closed the Modbus TCP link
#: between polls at 30 s (hardware test 2026-12-22): the integration's entities are then unavailable and Home
#: Assistant drops every service call to them with no more than a warning, so SpotNav's writes never land. At 5 s the
#: link stayed up. 2.14.3 keeps control available on an idle link (upstream PR #305) and raises its own Repairs issue,
#: so the check holds only up to 2.14.2 (`ECOFLOW_FIXED_IN`).
ECOFLOW_SCAN_KEY: Final = "scan_interval"
ECOFLOW_SCAN_DEFAULT_S: Final = 5.0
ECOFLOW_SCAN_MAX_S: Final = 10.0
#: The release that keeps control available at any poll interval (PR #305) and writes its values on every poll
#: (PR #306, so `site/steady_reading.py`'s heartbeat is needed only before it). A pre-release of it counts as it.
ECOFLOW_FIXED_IN: Final = "2.14.3"
#: Its model (`inverter_model`) and the default where none is stored (`DEFAULT_INVERTER_MODEL`).
ECOFLOW_MODEL_KEY: Final = "inverter_model"
ECOFLOW_MODEL_DEFAULT: Final = "powerocean_three_phase"
#: The config entry minor version (2.14.3's `config_flow.MINOR_VERSION`) from which a Battery Hold equal to the
#: model's default is not stored: a missing value means the model's default (`ECOFLOW_HOLD_BY_MODEL`).
ECOFLOW_MODEL_DEFAULTS_MINOR: Final = 3
#: The integration releases whose per-model Battery Hold defaults (`ECOFLOW_HOLD_BY_MODEL`) were read and tested:
#: from 2.14.3 (a pre-release of it, and of any later release in the range, counting) up to, not including, 2.16
#: (2.15.0-beta.2 keeps 2.14.3's per-model defaults and its config entry minor version 3). Any other
#: release (a later one may change a model's default, an older one has no per-model defaults) reads a missing Battery
#: Hold as `native` (fail closed) until the table is checked against it.
ECOFLOW_MODEL_DEFAULTS_FROM: Final = "2.14.3"
ECOFLOW_MODEL_DEFAULTS_BEFORE: Final = (2, 16)
#: Each known model's default Battery Hold (2.14.3 `ModelTraits.battery_hold`): native on the PowerOcean Plus only.
#: A model not named here is taken as native (fail closed).
ECOFLOW_HOLD_BY_MODEL: Final[dict[str, str]] = {
    "powerocean_single_phase": "emulated",
    "powerocean_three_phase": "emulated",
    "powerocean_plus": "native",
    "powerocean_dc_fit": "emulated",
    "ocean_2": "emulated",
    "ocean_2_single_phase": "emulated",
    "ocean_2_plus_single_phase": "emulated",
}


def from_release(version: str | None, release: str) -> bool | None:
    """Whether `version` is `release` or later, a pre-release of `release` counting as it (`2.14.3b1` is 2.14.3);
    `None` when either does not parse."""
    ours, theirs = parse(version), parse(release)
    if ours is None or theirs is None:
        return None
    return ours[0] >= theirs[0]


def ecoflow_fixed(version: str | None) -> bool:
    """Whether the integration's loaded version is `ECOFLOW_FIXED_IN` or later; `False` when it cannot be read or
    parsed (fail closed: the checks and the heartbeat of 2.14.2 and older stay)."""
    return from_release(version, ECOFLOW_FIXED_IN) is True


def ecoflow_model_defaults_trusted(version: str | None) -> bool:
    """Whether the per-model Battery Hold defaults hold for the loaded release `version`: in
    [`ECOFLOW_MODEL_DEFAULTS_FROM`, `ECOFLOW_MODEL_DEFAULTS_BEFORE`), a pre-release counting as its release (`2.14.3b2`
    `2.14.4-beta.1` and `2.15.0b1` in, `2.16.0b1` out); `False` when it cannot be read or parsed (fail closed)."""
    parsed = parse(version)
    if parsed is None or from_release(version, ECOFLOW_MODEL_DEFAULTS_FROM) is not True:
        return False
    return parsed[0] < ECOFLOW_MODEL_DEFAULTS_BEFORE


#: The integration's action that sets a mode, its power and an expiry in one call (`services.py`
#: `SERVICE_SET_BATTERY_COMMAND`): `async_set_command` sets the same mode and powers as the select and the numbers and
#: runs the same `async_apply`, so the same registers, the same hold and the same heartbeat. Its fields
#: (`SET_BATTERY_COMMAND_SCHEMA`): `device_id` (required up to 2.7.x, optional later), `mode` (a `ControlFeature`
#: value), `power` (W, >= 0; required and not 0 for a mode with a power, refused for one without), `charge_limit_soc`
#: (%, kept by the integration: never sent by SpotNav) and `expire_in` (s, 60-86400). With `expire_in` the mode goes
#: back to Automatic unless the same call comes again in time (`control.py` `_expire_command`, checked at each poll,
#: so up to one poll interval late; Modbus Control stays on), and the integration then fires `ECOFLOW_EXPIRED_EVENT`
#: (data `device_id`, `entity_id` of the Battery Mode select, `mode` that expired; `coordinator.py`
#: `_command_expired`). Automatic is never given an expiry; selecting a mode on the select, or Modbus Control off,
#: drops the expiry. The Control Status sensor's attribute `ECOFLOW_EXPIRES_AT_ATTR` (`sensor.py`) says when the
#: running command expires (`None`: it does not).
ECOFLOW_COMMAND_SERVICE: Final = "set_battery_command"
ECOFLOW_EXPIRE_FIELD: Final = "expire_in"
ECOFLOW_EXPIRE_MIN_S: Final = 60
ECOFLOW_EXPIRE_MAX_S: Final = 86_400
ECOFLOW_EXPIRED_EVENT: Final = f"{ECOFLOW_DOMAIN}_command_expired"
ECOFLOW_EXPIRES_AT_ATTR: Final = "expires_at"
#: The releases whose action was read with the fields above: from 2.7.0 (the first with `expire_in`, tag v2.7.0
#: `649efb6`) through 2.15.0-beta.3, up to, not including, 2.16. 2.7.0-beta.1 and -beta.2 named the field `timeout`
#: (renamed in -beta.3), so a pre-release of 2.7.0 does not count; one of any later release in the range does. Any
#: other release (an older one has no such action, a later one may change it) keeps the entity path (fail closed).
ECOFLOW_EXPIRE_FROM: Final = "2.7.0"
ECOFLOW_EXPIRE_BEFORE: Final = (2, 16)


def ecoflow_expire_service(version: str | None) -> bool:
    """Whether the loaded release `version` has `ECOFLOW_COMMAND_SERVICE` with `expire_in` as read: in
    [`ECOFLOW_EXPIRE_FROM`, `ECOFLOW_EXPIRE_BEFORE`), a pre-release of a later release counting as it, one of 2.7.0
    itself not (`2.7.0b2` still had `timeout`); `False` when it cannot be read or parsed (fail closed: the entity
    path)."""
    parsed = parse(version)
    if parsed is None or below(version or "", ECOFLOW_EXPIRE_FROM) is not False:
        return False
    return parsed[0] < ECOFLOW_EXPIRE_BEFORE


#: The config entry minor version (EF-PowerOcean-TcpModbus `config_flow.MINOR_VERSION`) from which the integration
#: has copied its settings from `data` to `options` and reads options only: a value left in `data` is not run on.
ECOFLOW_OPTIONS_ONLY_MINOR: Final = 2


def _setting(data: Mapping[str, Any], options: Mapping[str, Any], key: str, minor_version: int | None = None) -> Any:
    """A setting as the integration reads it; `None` where it has none. From minor version
    `ECOFLOW_OPTIONS_ONLY_MINOR` its options only (a stale `battery_hold: native` left in `data` must not block for
    ever); before it, or where the minor version cannot be read, its options, else what its setup stored."""
    if isinstance(minor_version, int) and minor_version >= ECOFLOW_OPTIONS_ONLY_MINOR:
        return options.get(key)
    if key in options:
        return options[key]
    return data.get(key)


def ecoflow_battery_hold_default(
    data: Mapping[str, Any], options: Mapping[str, Any], minor_version: int | None = None, version: str | None = None
) -> str:
    """The Battery Hold the integration runs on where none is stored.

    `native` up to 2.14.2 (`DEFAULT_BATTERY_HOLD`). From 2.14.3 (config entry `minor_version` 3, whose migration drops
    a stored value equal to the model's default) the model's default (`ECOFLOW_HOLD_BY_MODEL`; no model stored: the
    three-phase PowerOcean). Only where the entry's minor version says 2.14.3 and the loaded release is one the table
    was tested on (`ecoflow_model_defaults_trusted`: 2.14.3 up to 2.16): an entry or a release that cannot be read,
    an older release (a downgrade keeps the entry's minor version), a later one (its defaults not checked) or an
    unknown model read as `native` (fail closed)."""
    if (
        not isinstance(minor_version, int) or minor_version < ECOFLOW_MODEL_DEFAULTS_MINOR
        or not ecoflow_model_defaults_trusted(version)
    ):
        return "native"
    model = _setting(data, options, ECOFLOW_MODEL_KEY, minor_version)
    model_text = ECOFLOW_MODEL_DEFAULT if model is None else str(model).strip().lower()
    return ECOFLOW_HOLD_BY_MODEL.get(model_text, "native")


def _ecoflow_settings(
    data: Mapping[str, Any], options: Mapping[str, Any], minor_version: int | None, version: str | None
) -> tuple[SettingFlag, ...]:
    flags: list[SettingFlag] = []
    hold = _setting(data, options, ECOFLOW_HOLD_KEY, minor_version)
    hold_text = (
        ecoflow_battery_hold_default(data, options, minor_version, version)
        if hold is None else str(hold).strip().lower()
    )
    if hold_text != ECOFLOW_HOLD_OK:
        # Anything but Emulated (an unknown value too) holds control back: fail closed.
        flags.append(SettingFlag(ECOFLOW_DOMAIN, ECOFLOW_HOLD_KEY, hold_text))
    if ecoflow_fixed(version):
        # 2.14.3 keeps control available at any poll interval: no check (a version not read keeps it).
        return tuple(flags)
    scan = _setting(data, options, ECOFLOW_SCAN_KEY, minor_version)
    try:
        scan_s = ECOFLOW_SCAN_DEFAULT_S if scan is None else float(scan)
    except (TypeError, ValueError):
        scan_s = float("nan")
    if not scan_s <= ECOFLOW_SCAN_MAX_S:  # a value that does not read as a number fails too
        flags.append(SettingFlag(ECOFLOW_DOMAIN, ECOFLOW_SCAN_KEY, str(scan)))
    return tuple(flags)


@dataclass(frozen=True, slots=True)
class SettingCheck:
    """The check of an integration's options for a recipe's brand: every setting that breaks its control."""

    #: The recipe's brand (`commands.BrandControl.brand`): no other brand is ever read or blocked by it.
    brand: str
    #: The integration (the platform of the plant's control entities, the domain of their config entry).
    domain: str
    #: Called with the config entry's `data`, `options`, `minor_version` and the integration's loaded version
    #: (`None` where either cannot be read: the check must then fail closed).
    check: Callable[[Mapping[str, Any], Mapping[str, Any], int | None, str | None], tuple[SettingFlag, ...]]


SETTING_CHECKS: Final[tuple[SettingCheck, ...]] = (
    SettingCheck("ecoflow", ECOFLOW_DOMAIN, _ecoflow_settings),
)


def setting_check(brand: str | None, domain: str | None = None) -> SettingCheck | None:
    """The check for a recipe's brand (and, given, the integration of its control entities); `None` where there is
    none."""
    for check in SETTING_CHECKS:
        if check.brand == brand and (domain is None or check.domain == domain):
            return check
    return None


def setting_flags(
    brand: str | None,
    domain: str | None,
    data: Mapping[str, Any],
    options: Mapping[str, Any],
    *,
    minor_version: int | None = None,
    version: str | None = None,
) -> tuple[SettingFlag, ...]:
    """The flags of an integration's config entry (`data`, `options`, its `minor_version`) and its loaded `version`
    for a recipe's brand: each setting that breaks the control; none for a brand and integration `SETTING_CHECKS`
    does not name. An entry or a version not given counts as unreadable (fail closed)."""
    check = setting_check(brand, domain)
    return () if check is None or domain is None else check.check(data, options, minor_version, version)
