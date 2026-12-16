"""The last Home Assistant stop's hand-back of the battery and the export limit, kept in the battery control's store.

The battery control's own log lives in memory and every restart empties it, so no debug bundle could show whether a
stop's hand-back reached the plant. One small record is kept instead: when, what was held, the outcome and how long it
took. The next start reads it back and the diagnostics show it.

Outcomes: `nothing` (nothing was held), `written` (held, and nothing held after the hand-back), `failed` (still held
after it, or it raised) and `cut` (the stop's deadline ended it first). What is still held is handed back at the next
start either way.
"""

from __future__ import annotations

import logging
from typing import Any

_LOGGER = logging.getLogger(__package__)

#: The store's key.
STORE_KEY = "last_stop"
OUTCOMES = ("nothing", "written", "failed", "cut")


def held_roles(control: Any) -> list[str]:
    """What the battery control holds now: the battery, the export limit, a Deye's time-of-use table."""
    roles = [
        role for role, executor in (("battery", control.executor), ("export", control.export_executor))
        if executor is not None and control._holding(executor)  # noqa: SLF001 - its own helper
    ]
    if control._tou_holds():  # noqa: SLF001 - its own helper
        roles.append("tou")
    return roles


def outcome(before: list[str], after: list[str], *, raised: bool = False, cut: bool = False) -> str:
    if not before:
        return "nothing"
    if cut:
        return "cut"
    if raised or after:
        return "failed"
    return "written"


def record(
    *, at: str, ha_state: str, before: list[str], after: list[str], seconds: float, result: str,
) -> dict[str, Any]:
    """The record as stored: small, plain values only."""
    return {
        "at": at, "ha_state": ha_state, "outcome": result, "held": list(before), "still_held": list(after),
        "s": round(seconds, 1),
    }


def log(entry_id: str, row: dict[str, Any]) -> None:
    """INFO when written or nothing was held; WARNING otherwise, so it is among the warnings kept across restarts."""
    if row["outcome"] in ("nothing", "written"):
        _LOGGER.info(
            "SpotNav battery control %s: hand-back at Home Assistant's stop: %s (held %s) in %ss",
            entry_id, row["outcome"], ", ".join(row["held"]) or "nothing", row["s"],
        )
        return
    _LOGGER.warning(
        "SpotNav battery control %s: hand-back at Home Assistant's stop: %s (held %s, still held %s) after %ss; it is"
        " handed back at the next start", entry_id, row["outcome"], ", ".join(row["held"]),
        ", ".join(row["still_held"]) or "nothing", row["s"],
    )


def load(value: Any) -> dict[str, Any] | None:
    """Storage is untrusted: only a mapping with a known outcome is a record."""
    if isinstance(value, dict) and value.get("outcome") in OUTCOMES:
        return dict(value)
    return None
