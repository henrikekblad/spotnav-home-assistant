"""What the charging controller answers and raises: its gate's protocol, its error, and the values its current's writes
and restores return."""

from __future__ import annotations

from typing import AsyncContextManager, Protocol

from homeassistant.exceptions import HomeAssistantError

from ...const import DOMAIN
from .decide.answers import CurrentRestore, RegulatedWrite, ResolvedCurrent

__all__ = ["AutomaticGate", "ChargingExecutionError", "CurrentRestore", "RegulatedWrite", "ResolvedCurrent"]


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
