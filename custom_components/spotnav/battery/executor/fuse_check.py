"""Whether the fuse needs a look now, between the timer's looks (`control/fuse_watch.py`): a reading of the site's
meter that shows the running command must give way. Pure, one call per reading at most once a second; it reads only
the rules the look itself runs, so a look it asks for does nothing it would not have done at the next timer look,
only sooner. A lowering is asked only once the clamp is a whole step under the running charge (`FUSE_LOWER_KW`, or
`FUSE_LOWER_A` on a phase): the fine trim is the timer's, since each lowering is a write against the day's cap and a
wobbling house would otherwise spend it a second at a time. The hand-back is asked at once."""

from __future__ import annotations

from typing import Final

from ..plan_model import ACTION_EXPORT_DISCHARGE, ACTION_GRID_CHARGE, ACTION_HOLD
from .const import PEAK_COVER_A, RATE_STEP_KW, RESTORE_HEADROOM_A, _RAISES_IMPORT
from .fuse import _import_headroom_a, _kw, grid_charge_cap_kw, phase_charge_kw
from .state import ExecInputs, ExecState

#: What a fuse look is for (the diagnostics' count): the hand-back under `RESTORE_HEADROOM_A`, a hold's peak cover
#: under `PEAK_COVER_A`, a grid charge whose clamp is now under its rate.
NEED_HAND_BACK: Final = "hand_back"
NEED_PEAK_COVER: Final = "peak_cover"
NEED_LOWER: Final = "lower"
#: A grid charge is lowered between the timer's looks only when its clamp is this far under its rate (kW, the rate's
#: own step up), or `FUSE_LOWER_A` on the phases the charge lands on where that is less.
FUSE_LOWER_KW: Final = RATE_STEP_KW
#: The same on a phase (A): a charge per phase is lowered when a phase's room is this far under its command. About
#: `FUSE_LOWER_KW` on three phases, and a quarter amp inside the guard band: a charge sized to `HEADROOM_MARGIN_A`
#: is lowered before the headroom reaches `RESTORE_HEADROOM_A`, where the hand-back is asked at once.
FUSE_LOWER_A: Final = 0.75


def fuse_look_needed(state: ExecState, inputs: ExecInputs, *, grid_targets: bool = False, slow: bool = False) -> str | None:
    """Why the running command must give way now (`NEED_*`), `None` when nothing must: only ever a hand-back, a
    hold let go, or a grid charge lowered, never anything that raises. `grid_targets`: the recipe's targets per phase
    are the grid's (`PhaseControl.target_kind`). `slow`: a cloud recipe (`BrandControl.slow`), which only hands back
    sooner (its rate changes wait `min_change_s` anyway, and it keeps no peak cover)."""
    if state.phase != "active" or not inputs.measurement_ok:
        return None
    action = state.action
    left = state.leaving  # an action whose stop has not read back counts as still running (`ExecState.leaving`)
    if action in _RAISES_IMPORT or action == ACTION_EXPORT_DISCHARGE or left is not None:
        adds = action in _RAISES_IMPORT or left in _RAISES_IMPORT
        headroom = inputs.headroom_a if adds else _import_headroom_a(inputs)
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
        step = _kw(FUSE_LOWER_A, inputs.volts_between_phases) / 3
        if any(rate <= commanded - step for rate, commanded in zip(rates, state.phase_kw, strict=True)):
            return NEED_LOWER
        return None
    phases = min(max(inputs.charge_phases, 1), 3)
    step = min(FUSE_LOWER_KW, _kw(FUSE_LOWER_A, inputs.volts_between_phases) * phases / 3)
    cap = grid_charge_cap_kw(inputs, state.rate_kw, yield_now=False)
    if cap is not None and cap <= state.rate_kw - step:
        return NEED_LOWER
    return None
