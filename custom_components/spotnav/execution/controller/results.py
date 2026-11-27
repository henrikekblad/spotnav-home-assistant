"""What the charging controller answers and raises: its gate's protocol, its error, and the values its current's writes
and restores return."""

from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncContextManager, Literal, Protocol

from homeassistant.exceptions import HomeAssistantError

from ...const import DOMAIN


class AutomaticGate(Protocol):
    """The execution boundary's answer to "may an automatic decision act now" (`AutoExecutor`).

    `automatic_turn` holds the boundary's own lock for as long as the decision acts, so a person's
    Start, Stop or pause cannot land between the answer and the command; `automatic_allowed` is the same
    answer read without it, for a decision already inside the boundary (a restore, an install).
    `holds_charger_off` says a person's Stop pauses Auto: any charge the charger begins then is stopped.
    """

    def automatic_turn(self, kind: str) -> AsyncContextManager[bool]: ...

    def automatic_allowed(self, kind: str) -> bool: ...

    def holds_charger_off(self) -> bool: ...


class ChargingExecutionError(HomeAssistantError, RuntimeError):
    """An installation step that failed, named by a stable code.

    Payload validation raises `ValueError` (a 400). This type covers steps after a plan is accepted
    (persisting, arming, rolling back), so a caller can tell "refused" from "accepted but the charger
    could not be brought to it". A Home Assistant error translated by its code, so a button or a service
    call shows the person a sentence.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message, translation_domain=DOMAIN, translation_key=code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ResolvedCurrent:
    """The best available answer to "what current is this charger about to use", with provenance.

    `source == "setpoint"` means the value came from the current-limit entity's live state, not from
    anything SpotNav requested; callers must never report it as an explicit request. `"assumed"` (only from
    `balancing_current`) is what load balancing reckons a running charge with neither at: never a request either.
    """

    amps: int | None
    source: Literal["requested", "setpoint", "assumed", "unknown"]


@dataclass(frozen=True, slots=True)
class RegulatedWrite:
    """The answer to one regulator write: what was done and why.

    `outcome` is `wrote`, `held`, `stopped` or `held_at_floor`; `code` is the adapter's stable outcome code (or
    `safety_stop`/`pause`); `written` says whether the current went out, so the caller can keep its
    damping state honest about what is really on the charger. `stop_sent` (for `stopped`) says whether a stop
    command went out in this call: one already on its way, or a charger already off, sends none.
    """

    outcome: str
    code: str
    written: bool
    stop_sent: bool = True


@dataclass(frozen=True, slots=True)
class CurrentRestore:
    """One charger's answer to `ChargingController.async_restore_current`."""

    outcome: str
    code: str | None
    from_a: int | None
    to_a: int | None
