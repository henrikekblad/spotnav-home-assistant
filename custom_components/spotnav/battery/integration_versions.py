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
#: Its Poll Interval (`scan_interval`, s, 2-30, default 5). At 30 s the inverter closed the Modbus TCP link between
#: polls (hardware test 2026-12-22): the integration's entities are then unavailable and Home Assistant drops every
#: service call to them with no more than a warning, so SpotNav's writes never land. At 5 s the link stayed up.
ECOFLOW_SCAN_KEY: Final = "scan_interval"
ECOFLOW_SCAN_DEFAULT_S: Final = 5.0
ECOFLOW_SCAN_MAX_S: Final = 10.0


def _setting(data: Mapping[str, Any], options: Mapping[str, Any], key: str) -> Any:
    """A setting as the integration reads it: its options, else what its setup stored; `None` where neither has it."""
    if key in options:
        return options[key]
    return data.get(key)


def ecoflow_battery_hold_default(data: Mapping[str, Any], options: Mapping[str, Any]) -> str:
    """The Battery Hold the integration runs on where none is stored: `native` in 2.14.2 (`DEFAULT_BATTERY_HOLD`).

    The one place for the default: an upstream change (MaxGrmm/EF-PowerOcean-TcpModbus PR #296, open on 2026-12-22)
    makes it depend on the model (the Ocean 2 models emulated) and removes a stored value equal to the model's default.
    Once released, read the model from `data` here."""
    del data, options
    return "native"


def _ecoflow_settings(data: Mapping[str, Any], options: Mapping[str, Any]) -> tuple[SettingFlag, ...]:
    flags: list[SettingFlag] = []
    hold = _setting(data, options, ECOFLOW_HOLD_KEY)
    hold_text = ecoflow_battery_hold_default(data, options) if hold is None else str(hold).strip().lower()
    if hold_text != ECOFLOW_HOLD_OK:
        # Anything but Emulated (an unknown value too) holds control back: fail closed.
        flags.append(SettingFlag(ECOFLOW_DOMAIN, ECOFLOW_HOLD_KEY, hold_text))
    scan = _setting(data, options, ECOFLOW_SCAN_KEY)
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
    check: Callable[[Mapping[str, Any], Mapping[str, Any]], tuple[SettingFlag, ...]]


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
    brand: str | None, domain: str | None, data: Mapping[str, Any], options: Mapping[str, Any]
) -> tuple[SettingFlag, ...]:
    """The flags of an integration's config entry (`data`, `options`) for a recipe's brand: each setting that breaks
    the control; none for a brand and integration `SETTING_CHECKS` does not name."""
    check = setting_check(brand, domain)
    return () if check is None or domain is None else check.check(data, options)
