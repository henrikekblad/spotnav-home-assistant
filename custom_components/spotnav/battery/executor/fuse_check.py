"""Whether the fuse needs a look now, between the timer's looks (`control/fuse_watch.py`): a reading of the site's
meter that shows the running command must give way. Pure, one call per reading at most once a second; it reads only
the rules the look itself runs, so a look it asks for does nothing it would not have done at the next timer look,
only sooner."""

from __future__ import annotations

from typing import Final

from ..plan_model import ACTION_EXPORT_DISCHARGE, ACTION_GRID_CHARGE, ACTION_HOLD
from .const import PEAK_COVER_A, PHASE_TOLERANCE_KW, RATE_TOLERANCE_KW, RESTORE_HEADROOM_A, _RAISES_IMPORT
from .fuse import _import_headroom_a, grid_charge_cap_kw, phase_charge_kw
from .state import ExecInputs, ExecState

#: What a fuse look is for (the diagnostics' count): the hand-back under `RESTORE_HEADROOM_A`, a hold's peak cover
#: under `PEAK_COVER_A`, a grid charge whose clamp is now under its rate.
NEED_HAND_BACK: Final = "hand_back"
NEED_PEAK_COVER: Final = "peak_cover"
NEED_LOWER: Final = "lower"


def fuse_look_needed(state: ExecState, inputs: ExecInputs, *, grid_targets: bool = False, slow: bool = False) -> str | None:
    """Why the running command must give way now (`NEED_*`), `None` when nothing must: only ever a hand-back, a
    hold let go, or a grid charge lowered, never anything that raises. `grid_targets`: the recipe's targets per phase
    are the grid's (`PhaseControl.target_kind`). `slow`: a cloud recipe (`BrandControl.slow`), which only hands back
    sooner (its rate changes wait `min_change_s` anyway, and it keeps no peak cover)."""
    if state.phase != "active" or not inputs.measurement_ok:
        return None
    action = state.action
    if action in _RAISES_IMPORT or action == ACTION_EXPORT_DISCHARGE:
        headroom = inputs.headroom_a if action in _RAISES_IMPORT else _import_headroom_a(inputs)
        if headroom is not None and headroom < RESTORE_HEADROOM_A:
            return NEED_HAND_BACK
    if slow:
        return None
    if action == ACTION_HOLD:
        headroom = inputs.headroom_a
        if state.covered_at is None and headroom is not None and headroom < PEAK_COVER_A:
            return NEED_PEAK_COVER
        return None
    if action != ACTION_GRID_CHARGE:
        return None
    if state.phase_kw is not None:
        rates, _why = phase_charge_kw(inputs, state.phase_kw, yield_now=False, grid=grid_targets)
        if rates is None:
            return NEED_LOWER
        if any(rate < commanded - PHASE_TOLERANCE_KW for rate, commanded in zip(rates, state.phase_kw, strict=True)):
            return NEED_LOWER
        return None
    cap = grid_charge_cap_kw(inputs, state.rate_kw, yield_now=False)
    if cap is not None and cap < state.rate_kw - RATE_TOLERANCE_KW:
        return NEED_LOWER
    return None
