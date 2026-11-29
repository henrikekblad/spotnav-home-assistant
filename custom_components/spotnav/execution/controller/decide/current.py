"""The charging current's decisions (the shell: `execution/controller/current.py`): whether a write may go out at all
(a modulation never lands under a stop on its way), what a start's write leaves owed and who must hear of it, the
current the person set taken up by a running charge, the current reckoned as configured, and the range a current is
refused outside."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from ...charger_outcomes import IN_EFFECT_OUTCOMES, MODULATION_WRITES, WRITE_LOWER_AGAIN, WRITE_REGULATOR, WRITE_RESEND, WRITE_SESSION_START
from ..const import ABSOLUTE_MAX_AMPS, ABSOLUTE_MIN_AMPS, REGULATED_SHUT_DOWN, REGULATED_STOPPING


def write_held(reason: str, *, shut_down: bool, stop_in_flight: bool) -> str | None:
    """Why a current write of `reason` is not sent at all, or `None`: a modulation (the regulator's, the sun's, the
    person's setting) never goes out once the controller is shut down, nor while a stop is on its way (on some
    chargers a current written while the stop lands lifts it). A start's, a restore's or a re-send's write is not held
    here."""
    if reason not in MODULATION_WRITES:
        return None
    if shut_down:
        return REGULATED_SHUT_DOWN
    if stop_in_flight:
        return REGULATED_STOPPING
    return None


StartWriteOwed = Literal["paid", "owed"]


def start_write_owed(
    reason: str, outcome: str, *, current_ready: Callable[[], bool], session_bound: bool
) -> StartWriteOwed | None:
    """What a session's write (a start's, a re-send's) leaves of the session's current owed: `paid` once in effect,
    `owed` while the charger's integration has not loaded its current service or entity (a session-bound number has
    its own wait), else `None` (nothing changes). `current_ready` is asked only for a session's write not in effect."""
    if reason not in (WRITE_SESSION_START, WRITE_RESEND):
        return None
    if outcome in IN_EFFECT_OUTCOMES:
        return "paid"
    if not current_ready() and not session_bound:
        return "owed"
    return None


def tells_site(reason: str, outcome: str) -> bool:
    """Whether a write in effect is told to the site: every one but the regulator's own, which it knows."""
    return reason not in (WRITE_REGULATOR, WRITE_LOWER_AGAIN) and outcome in IN_EFFECT_OUTCOMES


def setting_amps(value: object) -> int | None:
    """The charging current the person set, as a start reads it: a whole positive number, else none."""
    return value if isinstance(value, int) and value > 0 else None


def setting_applies(amps: int | None, origin: str | None) -> bool:
    """Whether the current the person set is taken up by the charge that runs: one is set and a charge of SpotNav's
    runs that is not the sun's (the sun writes its own current, under the setting as its ceiling)."""
    return amps is not None and origin is not None and origin != "solar"


def setting_written(
    *, commandable: bool, switch_only: bool, control_on: bool, balancing_paused: bool, stop_in_flight: bool
) -> bool:
    """Whether the current the person set is written to the charger now, or only recorded as the charge's request: a
    charger whose current SpotNav sets, with the charge on, not held paused by load balancing, no stop on its way."""
    return commandable and not switch_only and control_on and not balancing_paused and not stop_in_flight


def setting_retry_wait_s(policy_wait_s: float) -> float:
    """How long a write the charger's rate limit held back waits: a second past the policy's wait, at least one."""
    return max(1.0, policy_wait_s + 1.0)


def configured_current_a(
    setting: int | None, plan_amps: int | None, requested_a: int | None
) -> float | None:
    """The charging current the person set, else the plan's, else the last one asked for; `None` when none is (or the
    one found is not positive)."""
    amps = setting
    if amps is None and plan_amps is not None:
        amps = plan_amps
    if amps is None:
        amps = requested_a
    return None if amps is None or amps <= 0 else float(amps)


def in_absolute_range(amps: float | None) -> bool:
    """Whether a current read back lies in the supported range."""
    return amps is not None and ABSOLUTE_MIN_AMPS <= amps <= ABSOLUTE_MAX_AMPS


def amps_refused(amps: int, *, minimum: float | None = None, maximum: float | None = None) -> str | None:
    """Why a current is refused, or `None`: outside the supported range, or outside the charger's own limit (its
    current-limit number's `min` and `max`, when they are numbers)."""
    if amps < ABSOLUTE_MIN_AMPS or amps > ABSOLUTE_MAX_AMPS:
        return "Charging current is outside the supported range"
    if minimum is not None and amps < minimum:
        return f"Charging current must be at least {minimum:g} A"
    if maximum is not None and amps > maximum:
        return f"Charging current must be at most {maximum:g} A"
    return None
