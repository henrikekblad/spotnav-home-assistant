"""The battery's reaction margin in the shell: each grid charge's rate change SpotNav writes timed until the battery
follows it, kept in the store, and the margin the fuse guard and the plan count from it (`battery/reaction.py`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util

from ..commands import control_for
from ..executor import HEADROOM_MARGIN_A, ExecInputs, ExecState, Executor, StepResult
from ..plan_model import ACTION_GRID_CHARGE
from ..reaction import Margin, reaction_margin_a

_STEP_FAILED = "reaction"


def _charge_target_kw(state: ExecState) -> float | None:
    """What an active grid charge commands the battery to take (kW): its rate, or its phases' charges summed."""
    if state.phase != "active" or state.action != ACTION_GRID_CHARGE:
        return None
    if state.phase_kw is not None:
        return float(sum(max(value, 0.0) for value in state.phase_kw))
    return float(state.rate_kw)


class Reaction:
    """The reaction margin. A mixin of `BatteryControl`, on its state (`response`)."""

    def reaction(self, now: datetime | None = None) -> Margin:
        """The battery's reaction margin now, and why (`reaction.reaction_margin_a`)."""
        executor = self.executor
        control = executor.control if executor is not None else control_for(self.facts.control_brand)
        peaks = getattr(self.site, "phase_peaks", None)
        rise = getattr(peaks, "rise", None)
        moment = (now or dt_util.now()).timestamp()
        return reaction_margin_a(self.response, rise, control, moment)

    def charge_margin_a(self, now: datetime | None = None) -> float:
        """The headroom a grid charge is sized to leave under the site's safety margin (A per phase): the guard's
        `HEADROOM_MARGIN_A` plus the reaction margin. The live clamp (`ExecInputs.charge_margin_a`) and the plan's
        charge cap (`plan_runtime.site_charge_room`) both read it here. Any failure counts the slow default."""
        try:
            return HEADROOM_MARGIN_A + self.reaction(now).margin_a
        except Exception:  # noqa: BLE001 - the margin must never stop a look: the cautious figure
            self._look_failed("reaction_margin")
            from ..reaction import SLOW_DEFAULT_A  # noqa: PLC0415

            return HEADROOM_MARGIN_A + SLOW_DEFAULT_A

    def _observe_response(self, now: datetime, power_kw: float | None, age_s: float | None) -> None:
        """A reading of the battery's own power: it may settle the change being timed."""
        try:
            self.response.observe(now, power_kw, age_s)
        except Exception:  # noqa: BLE001 - a timing must never stop a look
            self._look_failed(_STEP_FAILED)

    def _note_step(
        self, before: ExecState, executor: Executor, inputs: ExecInputs, result: StepResult, failed: tuple[str, ...],
    ) -> None:
        """After a step's writes: a new grid charge rate written is timed from the reading that asked for it
        (`_fuse_trigger_at`, a fuse look's) or from the step; a grid charge that ended drops what was timed. A recipe
        whose charge runs at the plant's own rate (`BrandControl.fixed_charge`) is never timed."""
        try:
            after = executor.state
            target = _charge_target_kw(after)
            if target is None:
                if _charge_target_kw(before) is not None:
                    self.response.cancel()
                return
            if executor.control.fixed_charge or not result.ops or failed:
                return
            previous = _charge_target_kw(before)
            if previous is not None and abs(previous - target) < 1e-6:
                return
            trigger = getattr(self, "_fuse_trigger_at", None)
            at = trigger if trigger is not None and trigger <= inputs.now else inputs.now
            self.response.wrote(at, target, inputs.facts.power_kw)
        except Exception:  # noqa: BLE001 - a timing must never stop a look
            self._look_failed(_STEP_FAILED)

    def _reaction_block(self) -> dict[str, Any] | None:
        """The reaction margin for the diagnostics: the latencies, the house's rise and the margin used."""
        try:
            margin = self.reaction()
        except Exception:  # noqa: BLE001 - diagnostics must never fail on one block
            return None
        return {
            **margin.as_dict(),
            "charge_margin_a": round(HEADROOM_MARGIN_A + margin.margin_a, 2),
            "guard_margin_a": HEADROOM_MARGIN_A,
            "dropped": self.response.dropped,
            "timing": self.response.pending is not None,
        }
