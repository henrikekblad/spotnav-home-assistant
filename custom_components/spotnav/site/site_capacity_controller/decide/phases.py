"""The site's phases as pure decisions: one reading of L2's or L3's supply, what the readings say of them now, the
dead-phase hold's step, the single-phase conflict's steps, whether a charger reads a current on more than one phase,
and the phases a charger is reckoned on (`phases.py`, the mixin, reads the entities and the chargers, keeps the state
and logs, and calls these)."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from ...site_capacity import classify_current, classify_power, PhaseName, PhaseValue

Evidence = Literal["dead", "live"]


def supply_reading(
    state: str, unit: object, kind: str, *, age_s: float, max_age_s: float
) -> float | None:
    """One entity's reading for the dead-phase evidence: a voltage taken as it reads (0 V is the evidence looked for,
    which the voltage's own check refuses), in V only; a power or a current as the site classifies it; `None` where
    it is unusable, not finite or older than `max_age_s`."""
    if kind == "voltage":
        try:
            value: float | None = float(state)
        except (TypeError, ValueError):
            return None
        problem = None if str(unit or "").strip().lower() == "v" else "invalid"
    else:
        classify = classify_power if kind == "power" else classify_current
        value, problem = classify(state, unit)  # type: ignore[arg-type]
    if value is None or problem is not None:
        return None
    return value if math.isfinite(value) and age_s <= max_age_s else None


def other_phases_evidence(
    *,
    l1_v: float | None,
    others_v: Mapping[PhaseName, float | None],
    idle_readings: Mapping[PhaseName, Sequence[tuple[float | None, float]]],
    dead_below_v: float,
) -> Evidence | None:
    """What L2's and L3's readings say now. `live`: a voltage of one of them at or above `dead_below_v`, or a fresh
    power or current of one of them (`(reading, idle)`) above its idle mark, whatever its voltage reads: a phase that
    carries load has supply. `dead`: L1's voltage above it, theirs below it, and each one's power and current (where
    read) about nothing. `None`: neither (a missing or unknown reading is no evidence)."""
    if any(volts is not None and abs(volts) >= dead_below_v for volts in others_v.values()):
        return "live"
    if any(
        value is not None and abs(value) > idle for readings in idle_readings.values() for value, idle in readings
    ):
        return "live"
    if l1_v is None or l1_v < dead_below_v:
        return None
    for phase, volts in others_v.items():
        if volts is None:
            return None
        for value, idle in idle_readings.get(phase, ()):
            if value is None or abs(value) > idle:
                return None
    return "dead"


@dataclass(frozen=True, slots=True)
class DeadPhaseHold:
    """The dead-phase hold's state: since when L2 and L3 have read dead without a break, whether they are held as
    without supply, and whether L2 or L3 was seen live since the start."""

    since: float | None = None
    held: bool = False
    seen_live: bool = False


@dataclass(frozen=True, slots=True)
class DeadPhaseStep:
    """One step of the hold: its new state, whether the site runs on L1 now, and what changed (`held`: the hold began;
    `released`: a live phase ended it)."""

    hold: DeadPhaseHold
    on_l1: bool
    change: Literal["held", "released"] | None = None


def dead_phase_step(
    hold: DeadPhaseHold,
    *,
    evidence: Evidence | None,
    several_phases: bool,
    now: float,
    hold_s: float,
) -> DeadPhaseStep:
    """The dead-phase hold on this reading. A live L2 or L3, or a charger drawing on several phases, ends it for good
    (until a restart). Otherwise the dead evidence must have lasted `hold_s` once since the start; after that it counts
    at once whenever it is read again, and a reading that is no evidence (L1's voltage missing for a pass, L2's
    unknown; a load on L2 or L3 is live evidence, not this) keeps the site on L1: the hold stands until evidence ends it, it does not flip for one reading."""
    if evidence == "live" or several_phases:
        hold = replace(hold, seen_live=True)
    if hold.seen_live:
        released = hold.held
        return DeadPhaseStep(DeadPhaseHold(None, False, True), False, "released" if released else None)
    if evidence != "dead":
        return DeadPhaseStep(hold if hold.held else replace(hold, since=None), hold.held)
    if hold.held:
        return DeadPhaseStep(hold, True)
    since = now if hold.since is None else hold.since
    if now - since >= hold_s:
        return DeadPhaseStep(DeadPhaseHold(since, True, False), True, "held")
    return DeadPhaseStep(DeadPhaseHold(since, False, False), False)


@dataclass(frozen=True, slots=True)
class PhaseConflict:
    """The single-phase conflict's state: the settings it is judged on, since when a charger has read on several
    phases without a break, and the charger it stands for once judged."""

    config: str | None = None
    since: float | None = None
    charger: str | None = None


def conflict_settings(conflict: PhaseConflict, *, config_id: str, single_phase: bool) -> PhaseConflict:
    """The conflict as the site's settings leave it: judged afresh (nothing standing) once they change or while the
    site is not single-phase."""
    if conflict.config != config_id or not single_phase:
        return PhaseConflict(config_id, None, None)
    return conflict


@dataclass(frozen=True, slots=True)
class ConflictStep:
    """One judgement of the conflict: its new state, whether it stands, and whether it just began to."""

    conflict: PhaseConflict
    stands: bool
    began: bool = False


def conflict_judged(conflict: PhaseConflict, *, drawing: str | None, now: float, hold_s: float) -> ConflictStep:
    """The conflict judged on this reading (a single-phase site with none standing): it stands once a charger
    (`drawing`) has read on several phases without a break for `hold_s`."""
    if drawing is None:
        return ConflictStep(replace(conflict, since=None), False)
    since = now if conflict.since is None else conflict.since
    if now - since < hold_s:
        return ConflictStep(replace(conflict, since=since), False)
    return ConflictStep(replace(conflict, since=since, charger=drawing), True, True)


def draws_on_several_phases(values: Iterable[PhaseValue | None], *, max_age_s: float, live_a: float) -> bool:
    """Whether a charger's own reading shows a current above `live_a`, fresh (changed or reported within `max_age_s`),
    on more than one phase."""
    drawing = 0
    for value in values:
        if value is None or value.value is None or value.problem is not None:
            continue
        ages = [age for age in (value.age_s, value.report_age_s) if age is not None]
        if ages and min(ages) <= max_age_s and abs(value.value) > live_a:
            drawing += 1
    return drawing > 1


def reckoned_phases(
    site_phases: Sequence[PhaseName], *, phases: object, phase: object, switched_phases: object
) -> tuple[object, object]:
    """The phases a charger is reckoned on and its chosen phase: one, on the site's phase, on a single-phase site; a
    three-phase charger the sun forced to one phase is a single-phase one with none chosen; else its wiring."""
    if len(site_phases) == 1:
        return 1, site_phases[0]
    if phases == 3 and switched_phases == 1:
        return 1, None
    return phases, phase

