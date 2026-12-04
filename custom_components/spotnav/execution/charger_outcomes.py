"""The stable codes of a write to a charger and of a stop: what became of a current written (`ASSIGN_*`), a stop the
charger answered by holding the charge at its floor, the outcomes in which the current is in effect, and why a current
is written (`WRITE_*`). Pure: no Home Assistant imports, so the controller's pure decisions
(`execution/controller/decide/`) read them; `chargers/base.py` names them for every adapter."""

from __future__ import annotations

from typing import Final

# Why a write was not made, or what became of it: stable codes, never prose.
ASSIGN_ASSIGNED: Final = "assigned"
ASSIGN_BELOW_MINIMUM: Final = "below_minimum"
ASSIGN_NO_TARGET: Final = "no_connector_target"
ASSIGN_READ_FAILED: Final = "assigned_current_unreadable"
ASSIGN_WRITE_FAILED: Final = "write_failed"
ASSIGN_UNCONFIRMED: Final = "unconfirmed"
#: The charger already carries the value; nothing was sent.
ASSIGN_UNCHANGED: Final = "unchanged"
#: The write policy's minimum interval (or per-minute budget) has not elapsed.
ASSIGN_RATE_LIMITED: Final = "rate_limited"
#: The setting is stored in flash: never written from the regulator loop.
ASSIGN_FLASH_GUARD: Final = "flash_guard"
#: A write while paused would only be stored (Peblar), so none is made.
ASSIGN_IGNORED_WHILE_PAUSED: Final = "ignored_while_paused"
#: The number caps every charger of an installation that has more than one.
ASSIGN_INSTALLATION_SHARED: Final = "installation_shared"
#: Another system writes the same installation-wide limit (Perific balancing a Zaptec installation),
#: so SpotNav starts and stops only.
ASSIGN_EXTERNAL_BALANCER: Final = "external_balancer"
#: This charger has no way to take a current.
ASSIGN_UNSUPPORTED: Final = "unsupported"
#: The number's unit is neither A nor mA, so its value is never assumed to be amperes.
ASSIGN_UNIT_UNKNOWN: Final = "unit_unknown"
#: The entity is unavailable or gone.
ASSIGN_TARGET_UNAVAILABLE: Final = "target_unavailable"
#: The charge point stored the value but needs a reboot before it applies it.
ASSIGN_REBOOT_REQUIRED: Final = "reboot_required"

#: A stop that did not pause the charge: the charger (a Peblar out of its relay-protection pauses) lowered it to the
#: 6 A floor instead, so the charge runs on at that current. Truthy, but never a stop.
STOP_HELD_AT_FLOOR: Final = "held_at_floor"

#: Outcomes in which the charger now carries the requested current.
IN_EFFECT_OUTCOMES: Final = frozenset({ASSIGN_ASSIGNED, ASSIGN_UNCONFIRMED, ASSIGN_UNCHANGED})

# Why a current is being written: a session start (or a manual one), the regulator loop, the
# restore after active control is turned off, a re-send after the charger forgot its limit, the sun's own
# modulation on a site where the regulator does not write it, or a change of the current the person set, written to
# the charge that runs.
WRITE_SESSION_START: Final = "session_start"
WRITE_REGULATOR: Final = "regulator"
WRITE_RESTORE: Final = "restore"
WRITE_RESEND: Final = "resend"
WRITE_SOLAR: Final = "solar"
WRITE_SETTING: Final = "setting"
#: The one write that gives a charger back the current it had before SpotNav when its SpotNav entry is deleted for
#: good (`execution/charger_handback.py`): written once, so a flash-stored setting takes it too.
WRITE_HANDBACK: Final = "handback"
#: The regulator's lowering for the fuse, sent again as nothing shows that the charger took it
#: (`CurrentPath.lowering_doubt`): what was sent before does not stop it.
WRITE_LOWER_AGAIN: Final = "lower_again"
#: The writes that modulate a running charge, again and again: each obeys a charger's policy for repeated writes
#: (no flash-stored setting, the Easee's start floor held, the same value not sent twice) and never lands while a
#: stop is on its way.
MODULATION_WRITES: Final = frozenset({WRITE_REGULATOR, WRITE_LOWER_AGAIN, WRITE_SOLAR, WRITE_SETTING})
