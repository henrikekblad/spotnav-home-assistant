"""How often the battery's looks run (s): the shell's timer (`runtime.TICK_S`), the gate's one look between a write
and a fallback seen (`gate.EXPIRY_LOOK_S`) and the reaction margin's look (`reaction.LOOK_S`) all read it here. Pure."""

from __future__ import annotations

from typing import Final

TICK_S: Final = 10.0
