"""The values the charging controller's current answers with: what current it will use (`ResolvedCurrent`), one
regulator write (`RegulatedWrite`) and one restore (`CurrentRestore`). Plain data, beside the decisions that make them;
`execution/controller/results.py` names them for every caller."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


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
