"""The integration releases a battery's control is known to misbehave on, and the release that fixed it.

A battery integration's version is read from Home Assistant's loaded integration (`control/report.py`). A version in a
known bad range is flagged (`version_flag`): the card's checklist names the release to update to (`NEED_UPDATE`), the
diagnostics and the tester's report carry the flag. Where the bad range breaks the control itself (`blocks`), control
runs as shadow only until the integration is updated (`NEED_TOO_OLD`); reading the battery is never held back. A
version that cannot be read or parsed flags nothing.

Each floor comes from the integration's own issues and releases (`plans/research_similar/hw_quirks_2026-11-28.md`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

#: The checklist's code where the integration should be updated, control unaffected: `integration_update:<domain>:<min>`.
NEED_UPDATE: Final = "integration_update"
#: The checklist's code where control waits for the update (shadow only): `integration_too_old:<domain>:<min>`.
NEED_TOO_OLD: Final = "integration_too_old"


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
