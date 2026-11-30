"""What cannot be verified of a grid charge under the accepted HA-down risk, for the safety notices
(`notifications/safety.py`): read from the shell's own state (`Status.safety_cases` says when each is told)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ...notifications.safety import BATTERY_CASES, CASE_BATTERY_CONTACT, CASE_BATTERY_STOP, SafetyCase
from ..plan_model import ACTION_GRID_CHARGE
from .const import RESTORE_TOLD_TRIES


def cases(control: Any, now: datetime) -> list[SafetyCase]:
    """The battery's cases now (`control`: the `BatteryControl`)."""
    executor = control.executor
    if executor is None:
        return []
    state = executor.state
    if state.action != ACTION_GRID_CHARGE or state.phase not in ("restoring", "blocked"):
        return []
    stop = state.phase == "blocked" and bool(state.unrestored)
    contact = state.phase == "restoring" and any(attempts >= RESTORE_TOLD_TRIES for attempts, _at in state.retries.values())
    if not stop and not contact:
        return []
    options = control.options()
    cap = control._charge_limits(now, options, phased=executor.control.phased)[0]  # noqa: SLF001
    if control._cap_rule(options, cap, False, None) != "accepted":  # noqa: SLF001
        return []
    return [SafetyCase(CASE_BATTERY_STOP if stop else CASE_BATTERY_CONTACT)]


def view(control: Any) -> list[dict[str, Any]]:
    """The battery's cases standing now, with the words the phones got (`SafetyNotice.view`)."""
    notice = getattr(control.site, "safety_notice", None)
    return [] if notice is None else notice.view(codes=BATTERY_CASES)
