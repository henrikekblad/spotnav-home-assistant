"""Phase switching's decisions in the controller (the shell: `execution/controller/phases.py`; the per-plug-in state:
`execution/phase_switching.py`): whether the sun may switch, whether anything about phases is looked at, the settle
left, the current written before three phases while a charge runs, and three phases set back before a charge that is
not the sun's."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal


def may_switch(*, option: bool, given_up: bool, has_switch: bool) -> bool:
    """The first half of whether the sun may switch: the option on, not given up in this plug-in, a switch to use."""
    return option and not given_up and has_switch


def wired_for_switching(*, wiring: int | None, vehicle: int | None) -> bool:
    """The second half: the charger wired for three phases and the planned car's onboard charger not a one-phase one."""
    return wiring == 3 and vehicle != 1


def switching_kept(*, option: bool, switched_phases: int | None, confirming: int | None) -> bool:
    """Whether anything about phases is looked at: the option on, or a switch of ours kept or on its way."""
    return option or switched_phases is not None or confirming is not None


def settle_left_s(left_s: float, *, charger_switching: bool, recheck_s: float) -> float:
    """How long the settle of a switch still runs; while the charger reports that it is switching, at least
    `recheck_s` (it is looked at again then)."""
    return max(left_s, recheck_s) if charger_switching else left_s


@dataclass(frozen=True, slots=True)
class ThreePhaseFloor:
    """Before three phases while a charge runs: the current written first (`amps`), and the request it leaves
    (`requested`, lowered to it when above)."""

    amps: int
    requested: int | None


def three_phase_floor(min_current_a: float, *, floor_a: float, requested_a: int | None) -> ThreePhaseFloor:
    """The minimum current written before a switch up to three phases (a charger that jumped from one phase at its
    maximum to three would carry three times it), never below `floor_a`; the request is lowered to it."""
    amps = max(int(math.ceil(min_current_a - 1e-9)), int(floor_a))
    requested = amps if requested_a is not None and requested_a > amps else requested_a
    return ThreePhaseFloor(amps, requested)


RestoreAction = Literal["none", "later", "switch"]


@dataclass(frozen=True, slots=True)
class ThreePhaseRestore:
    """Three phases set back before a charge that is not the sun's: nothing to do (`none`), not while a charge may run
    on a charger that switches only at a start (`later`), or the switch (`switch`); `tried`: the one try after a
    give-up is spent."""

    action: RestoreAction
    tried: bool = False


def three_phase_restore(
    *,
    switched_phases: int | None,
    confirming: int | None,
    has_switch: bool,
    start_only_mid_charge: bool,
    given_up: bool,
    restore_tried: bool,
) -> ThreePhaseRestore:
    """A charger forced to one phase by us (our record, or a switch to one on its way) is set back to three, once per
    plug-in after a give-up; one that switches only at a start is never switched mid-charge (`start_only_mid_charge`:
    it charges, its status cannot be read, or the car draws with the control off). A charger we never switched is
    never touched."""
    if switched_phases != 1 and confirming != 1:
        return ThreePhaseRestore("none")
    if not has_switch:
        return ThreePhaseRestore("none")
    if start_only_mid_charge:
        return ThreePhaseRestore("later")
    if given_up:
        if restore_tried:
            return ThreePhaseRestore("none")
        return ThreePhaseRestore("switch", tried=True)
    return ThreePhaseRestore("switch")
