"""The overload's decisions and a regulated step's, as pure functions: whether a remembered pause is forgotten, where a
regulated step starts (`RegulationStart`'s numbers), whether a phase switch holds a step, the path a decision takes, a
must-lower's setpoint, the phases a cut again is judged on, the guard's word on a proposal, the yield stepper's verdict
on an overload and under the import target, whether a write is a must-lower, and the setpoints of a lowering and a raise
on the current's magnitude.

The mixins (`lowering.py`, `apply.py`, `stepping.py`) read the chargers, the dampers and the clock, call these and act
on what they return; nothing here reads a clock, a charger or Home Assistant. Times are epoch seconds."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from ....util import amps_at_floor
from ....execution.yield_stepping import YieldVerdict
from ...regulator import DIRECTION_UNKNOWN_REASONS, is_import_overload, RegulatorDecision
from ...site_capacity import PhaseName
from .reasons import (
    IMPORT_TARGET_REASONS,
    REASON_CHARGER_MEASUREMENT_UNUSABLE,
    REASON_MAGNITUDE_LOWERING,
    REASON_MAGNITUDE_RAISE,
    REASON_UNREAD_LOWERING,
)


def is_must_lower(decision: RegulatorDecision) -> bool:
    """Whether `decision` lowers a charger for an overload: an import overload (`is_import_overload`), one by |I|
    where the direction is not known (`REASON_MAGNITUDE_LOWERING`), or the lowering to its minimum of a charger whose
    own reading cannot be used (`REASON_UNREAD_LOWERING`). None is held by anything that is not about safety; all are
    re-checked on the fresh reading before they are written."""
    return is_import_overload(decision) or decision.reason in (REASON_MAGNITUDE_LOWERING, REASON_UNREAD_LOWERING)


def known_idle(
    *,
    start_pending: bool,
    last_draw: tuple[float, float] | None,
    charge_since: float | None,
    drawing_from_a: float,
    settled_s: float,
) -> bool:
    """Whether a charger whose own reading cannot be used is known to draw nothing (`ChargerRequest.known_idle`): no
    start of ours is on its way, and its last usable reading (`last_draw`: its highest phase and when that was read)
    showed less than `drawing_from_a`, on a reading taken `settled_s` or more into its charge (`charge_since`, `None`
    with no charge running). An OCPP charge point sends no meter values while no transaction runs, so its reading
    stands at 0 A, unreported; a reading from before the charge began, or from its first moments, says nothing of a
    car that started to draw since. Nothing known is never idle."""
    if start_pending or last_draw is None:
        return False
    amps, read_at = last_draw
    return amps < drawing_from_a and (charge_since is None or read_at >= charge_since + settled_s)


def unread_still_over(
    *,
    lowered_at: float | None,
    site_changed_at: float | None,
    site_reported_at: float | None,
    still_over_s: float,
    unchanged_s: float,
) -> bool:
    """Whether the minimum has not ended the overload of a charger whose own reading cannot be used. The site's
    reading that still shows it is new, its value changed `still_over_s` or more after the charger was at its minimum
    (`lowered_at`); or, on a meter that shows the very same value all along (a coarse one at a steady load), it was
    reported again `unchanged_s` or more after: a value only reported again may be a cached one, so it is given the
    longer time, never no end. Never with both times unknown. Epoch seconds."""
    if lowered_at is None:
        return False
    if site_changed_at is not None and site_changed_at >= lowered_at + still_over_s:
        return True
    return site_reported_at is not None and site_reported_at >= lowered_at + unchanged_s


def unread_over_phases(
    decision: RegulatorDecision,
    measured_margin_a: Mapping[PhaseName, float | None],
    direction_source: Mapping[PhaseName, object],
    signed_active_power_w: Mapping[PhaseName, float | None],
) -> list[PhaseName]:
    """The phases of an unread lowering's basis still over the limit on the fresh reading, counted as the decision
    counted them (`regulator.unread_lowering`): where the direction is not known (`decision.overload` false), never a
    phase known now to export."""
    over: list[PhaseName] = []
    for phase in decision.basis:
        margin = measured_margin_a.get(phase)
        if margin is None or margin >= 0.0:
            continue
        exporting = bool(direction_source.get(phase)) and (signed_active_power_w.get(phase) or 0.0) < 0.0
        if decision.overload or not exporting:
            over.append(phase)
    return over


def unread_fits_export(
    decision: RegulatorDecision, measured_margin_a: Mapping[PhaseName, float | None], added_a: float
) -> bool:
    """Whether taking `added_a` off a charger whose own reading cannot be used overloads no phase that nets to export:
    each such phase of the decision's basis has that much room. For the step to the minimum `added_a` is what was
    written less the minimum (all it asks for less the minimum where nothing was written); for the stop of a charger
    written its minimum it is that minimum, the most the stop can still take off."""
    for phase, basis in decision.basis.items():
        if basis.direction != "net_export":
            continue
        margin = measured_margin_a.get(phase)
        if margin is None or margin < added_a:
            return False
    return True


def unread_step_a(
    decision: RegulatorDecision,
    measured_margin_a: Mapping[PhaseName, float | None],
    *,
    from_a: float,
    minimum_a: float,
) -> float | None:
    """What the step toward the minimum of a charger whose own reading cannot be used is written as: the minimum, or,
    where a phase that nets to export has less room than that step takes off, as far down as that room allows (whole
    amps, never below the minimum); `None` where it allows no amp at all, or its room is not known. The next pass
    steps again from what was written."""
    rooms = [measured_margin_a.get(phase) for phase, basis in decision.basis.items() if basis.direction == "net_export"]
    if any(room is None for room in rooms):
        return None
    room = min((room for room in rooms if room is not None), default=None)
    if room is None or from_a - room <= minimum_a:
        return minimum_a
    setpoint = float(math.ceil(from_a - max(0.0, room) - 1e-9))
    return setpoint if setpoint < from_a else None


@dataclass(frozen=True, slots=True)
class DrawnAbove:
    """A charger seen drawing a step or more above what was written to it, in an overload: since when it has been
    asked to come down (`since`), what it read then and when that was read, and when it was last seen so."""

    since: float
    reading_a: float
    read_at: float | None
    seen_at: float


def drawn_above_written(
    *,
    seen: DrawnAbove | None,
    now: float,
    written_a: float | None,
    measured_a: float | None,
    charger_read_at: float | None,
    site_read_at: float | None,
    step_a: float,
    falling_a: float,
    catch_up_s: float,
    still_over_s: float,
    forget_s: float,
) -> tuple[DrawnAbove | None, bool]:
    """Whether a charger that reports its lowered limit as taken goes on drawing above it (a charge point that stores
    a limit without applying it, a car that ignores the pilot): what to remember, and whether the lowering counts as
    refused (the charge is then stopped).

    `measured_a` is the charger's highest own reading and `charger_read_at` when its value last changed (a value
    only reported again says nothing new of the car); `written_a` what was last written. Reading less than `step_a` above that, the charger follows: nothing is remembered. Otherwise the
    wait runs from the pass that first saw it so (the lowering is written again there, `step_start`), and it is refused
    once a reading of the charger taken `catch_up_s` or more after that still shows it, on a site reading taken
    `still_over_s` or more after it that is still over. A reading `falling_a` or more below the one the wait began
    on is a car on its way down: the wait begins anew from it. So does one not seen so for `forget_s`: that was
    another overload. Never on a reading from before the wait began, or with an unknown time. Epoch seconds."""
    if written_a is None or measured_a is None or measured_a < written_a + step_a:
        return None, False
    if seen is None or now - seen.seen_at > forget_s:
        return DrawnAbove(now, measured_a, charger_read_at, now), False
    newer = charger_read_at is not None and (seen.read_at is None or charger_read_at > seen.read_at)
    if newer and measured_a <= seen.reading_a - falling_a:
        return DrawnAbove(now, measured_a, charger_read_at, now), False
    refused = (
        charger_read_at is not None
        and charger_read_at >= seen.since + catch_up_s
        and site_read_at is not None
        and site_read_at >= seen.since + still_over_s
    )
    return replace(seen, seen_at=now), refused


def forgets_pause(
    *,
    previous_setpoint: float | None,
    min_current_a: float,
    charging: bool,
    start_pending: bool,
    stop_settling: bool,
) -> bool:
    """Whether a remembered pause (`previous_setpoint` below the minimum) is forgotten because the charger charges
    again (a start, a resume, a person): the next proposal is then a first write. Not while a stop of ours settles,
    whatever the proposal: the charger still reporting the charge has not answered that stop yet (a start of ours, or
    the charger seen off and charging again, ends the settle). A current written then would stand for one on a charger
    about to be stopped, and the resume, which gives back only a charge held below the minimum, would never come (the
    night of 2026-12-21)."""
    return (
        previous_setpoint is not None
        and previous_setpoint < min_current_a
        and (charging or start_pending)
        and not stop_settling
    )


def reads_from_charger(*, written_a: float | None, min_current_a: float, stop_settling: bool) -> bool:
    """Whether an overload may take the charger's own reading for what is on it (`charger_above_written`): something
    was written, and it is not a stop of ours still settling (the charger reads its old current until it answers)."""
    return not (written_a is None or (written_a < min_current_a and stop_settling))


def highest_basis_current(decision: RegulatorDecision) -> float | None:
    """The highest of the charger's own phase readings the decision used, `None` with none known."""
    measured = [basis.measured_current_a for basis in decision.basis.values() if basis.measured_current_a is not None]
    return max(measured) if measured else None


@dataclass(frozen=True, slots=True)
class StepStart:
    """Where a regulated step starts: the proposal (never above what was written once the charger's reading stands
    for what is on it), what is on the charger, and whether an overload's lowering is due."""

    proposed: float
    previous_setpoint: float | None
    overload: bool
    lowering_due: bool
    capped: bool


def step_start(
    *, proposed: float, previous_setpoint: float | None, on_charger: float | None, overload: bool
) -> StepStart:
    """A regulated step's start. `on_charger` is the charger's reading above what was written
    (`charger_above_written`) for an import overload, else `None`: the proposal is then capped at what was written
    (`capped`) and what is on the charger is that reading. The lowering is due for an overload whose proposal is below
    what is on the charger (or where nothing is known to be)."""
    capped = False
    if overload and on_charger is not None and previous_setpoint is not None:
        if proposed > previous_setpoint:
            proposed = previous_setpoint
            capped = True
        previous_setpoint = on_charger
    lowering_due = overload and (previous_setpoint is None or proposed < previous_setpoint)
    return StepStart(proposed, previous_setpoint, overload, lowering_due, capped)


def held_while_phases_settle(
    *, settling: bool, decision: RegulatorDecision, previous_setpoint: float | None
) -> bool:
    """Whether a charger whose phase switch settles is held this pass: no raise, no resume, no probe. A must-lower and
    any lowering still act."""
    if not settling:
        return False
    if is_must_lower(decision):
        return False
    proposed = decision.proposed_current_a
    return proposed is None or previous_setpoint is None or proposed >= previous_setpoint


RouteByDecision = Literal[
    "resume_direction_unknown",
    "resume_or_probe_unusable",
    "no_proposal",
    "magnitude_lowering",
    "magnitude_raise",
    "unread_lowering",
]


def route_by_decision(decision: RegulatorDecision, *, paused_by_balancing: bool) -> RouteByDecision | None:
    """The path a decision itself sends a governed charger on (`_charger_route`, after the probe, the lost measurement
    and a phase switch): no proposal (a balancing pause resumed, or nothing), the current's magnitude, else `None`
    (the fresh readings are re-checked, then the regulator's own current)."""
    if decision.proposed_current_a is None:
        if decision.reason in DIRECTION_UNKNOWN_REASONS and paused_by_balancing:
            return "resume_direction_unknown"
        if decision.reason == REASON_CHARGER_MEASUREMENT_UNUSABLE and paused_by_balancing:
            return "resume_or_probe_unusable"
        return "no_proposal"
    if decision.reason == REASON_UNREAD_LOWERING:
        return "unread_lowering"
    if decision.reason == REASON_MAGNITUDE_LOWERING:
        return "magnitude_lowering"
    if decision.reason == REASON_MAGNITUDE_RAISE:
        return "magnitude_raise"
    return None


def raise_held_while_paused(
    *,
    lowering_due: bool,
    previous_setpoint: float | None,
    min_current_a: float,
    proposed: float,
    paused_by_balancing: bool,
) -> bool:
    """Whether a raise of a charge load balancing paused is left to the resume and the probe (`paused_by_balancing`):
    never a regulator's raise of a stopped charger."""
    return (
        not lowering_due
        and previous_setpoint is not None
        and previous_setpoint < min_current_a
        and proposed > previous_setpoint
        and paused_by_balancing
    )


def guard_taken(
    *, rule: str | None, guarded_a: float, proposed: float, overload: bool, previous_setpoint: float | None
) -> bool:
    """Whether the step guard's proposal replaces the regulator's: it changed it, and it is not a hold of an overload
    (an overload takes the guard's gentler lowering, never its hold)."""
    return (
        rule is not None
        and guarded_a != proposed
        and not (overload and (previous_setpoint is None or guarded_a >= previous_setpoint))
    )


def yield_judges_overload(verdict: YieldVerdict | None) -> bool:
    """Whether the yield stepper judges an import overload: a battery whose yield is verified on this site, or a step
    into the battery's share, below the yield ceiling (`passthrough_ceiling` is not)."""
    return (
        verdict is not None
        and (verdict.yield_verified or verdict.battery_share_step)
        and verdict.reason != "passthrough_ceiling"
    )


def overload_target_a(*, proposed: float, previous_setpoint: float | None, verdict: YieldVerdict | None) -> float:
    """What an overload the stepper does not judge lowers to: its proposal, or the stepper's own lowering (a write below
    what is on the charger) where that is lower still."""
    stepped = (
        verdict.current_a
        if verdict is not None
        and verdict.action == "write"
        and verdict.current_a is not None
        and previous_setpoint is not None
        and verdict.current_a < previous_setpoint
        else None
    )
    return proposed if stepped is None else min(stepped, proposed)


@dataclass(frozen=True, slots=True)
class MustLowerCut:
    """An import overload's cut: the setpoint in whole amps, rounded down, and whether what is on the charger is
    already at or below it (nothing to lower)."""

    setpoint: int
    already_lowered: bool


def must_lower_cut(target_a: float, previous_setpoint: float | None) -> MustLowerCut:
    """The cut an import overload's step ends in (`_async_apply_must_lower`)."""
    setpoint = math.floor(target_a + 1e-9)
    return MustLowerCut(setpoint, previous_setpoint is not None and setpoint >= previous_setpoint)


def over_basis_phases(decision: RegulatorDecision, measured_margin_a: Mapping[PhaseName, float | None]) -> list[PhaseName]:
    """The phases of the decision's basis over the limit: by the headroom it was made on (`overloaded_phases`), or by
    the site's reading (a margin below zero)."""
    return [
        phase
        for phase in decision.basis
        if phase in decision.overloaded_phases
        or ((margin := measured_margin_a.get(phase)) is not None and margin < 0.0)
    ]


def basis_readings(decision: RegulatorDecision, now: float) -> list[tuple[float | None, float | None]]:
    """The charger's own phase readings the decision used, each with when it was taken (`None` unknown)."""
    return [
        (basis.measured_current_a, None if basis.measured_current_age_s is None else now - basis.measured_current_age_s)
        for basis in decision.basis.values()
    ]


def charger_read_at(decision: RegulatorDecision, now: float) -> float | None:
    """When the oldest of the charger's own phase readings the decision used was taken, `None` if any is unknown."""
    ages = [basis.measured_current_age_s for basis in decision.basis.values()]
    if not ages or any(age is None for age in ages):
        return None
    return now - max(ages)  # type: ignore[type-var]


def newest_read_at(ages_s: Sequence[float | None], now: float) -> float | None:
    """When the newest of these readings was taken, from their ages; `None` with none known."""
    known = [age for age in ages_s if age is not None]
    if not known:
        return None
    return now - min(known)


def phase_read_at(
    *, reported_at: float | None, signed_age_s: float | None, age_s: float | None, now: float
) -> float | None:
    """When one phase's reading was taken: its entity's `last_reported` where known, else reckoned back from its signed
    power's age, else its measured current's; `None` unknown."""
    if reported_at is not None:
        return reported_at
    age = signed_age_s if signed_age_s is not None else age_s
    if age is None:
        return None
    return now - age


def target_lowering(decision: RegulatorDecision, previous_setpoint: float | None) -> bool:
    """Whether `decision` is the import target lowering the charger below what was last written to it: a decision the
    target made that gives the charger more than it has is a raise."""
    proposed = decision.proposed_current_a
    return (
        decision.reason in IMPORT_TARGET_REASONS
        and proposed is not None
        and previous_setpoint is not None
        and proposed < previous_setpoint
    )


def write_must_lower(
    *, decision: RegulatorDecision, damping_reason: str, target_pause: bool, target_lowering: bool
) -> bool:
    """Whether a regulated write goes out as a must-lower (refused, the charger is stopped): an import overload, the
    damper's protection, or an urgent write that is not the import target's (its urgent lowering is no fuse matter)."""
    return (
        is_import_overload(decision)
        or damping_reason == "protection"
        or (damping_reason == "urgent" and not (target_pause or target_lowering))
    )


def lowering_fits_a(*, decision: RegulatorDecision, damping_reason: str, sole_charger: bool = True) -> float | None:
    """What a charger may go on carrying while an urgent lowering of it waits for the charger's next write
    (`ChargingController.async_apply_regulated_current`'s `fits_a`): the room the fuse leaves it with its own margin
    kept (`RegulatorDecision.fuse_room_a`), for a lowering that is no overload and not in the protection band only;
    such a lowering gives back the room a rate-limited charger's write keeps free, which is there for a house step
    within the write interval. `None` (the refused lowering stops the charge as before) for every other write, and on a
    site with more than one charger (`sole_charger` false): the allocator gives the chargers decided after this one the
    room of its lower proposal, not of the setting a held lowering keeps, so only a charger alone on the site may wait."""
    if not sole_charger or damping_reason != "urgent" or is_must_lower(decision):
        return None
    return decision.fuse_room_a


#: The longest a refused overload lowering may wait for the charger's next write (`ride_through_fits_a`): one write
#: interval of a cloud charger. A main fuse carries its own rating for good; a wait this short is no matter for it.
RIDE_THROUGH_MAX_WAIT_S = 60.0


def ride_through_fits_a(
    *,
    decision: RegulatorDecision,
    sole_charger: bool,
    site_phases: Sequence[PhaseName],
    margins_a: Mapping[PhaseName, float | None],
    phase_age_s: Mapping[PhaseName, float | None],
    max_age_s: float,
    safety_margin_a: float,
    wait_s: float,
    now: float,
    held_until: float | None,
) -> float | None:
    """What a charger may go on carrying while an overload's lowering, which its write interval refuses, waits for its
    next write (`ChargingController.async_apply_regulated_current`'s `fits_a`): the most it may carry with every phase
    of the site at or under the main fuse's own rating, never above it. The user's safety margin is spent for that one
    wait, nothing more. `None` (the refused lowering stops the charge as before) unless every one of these holds:

    * the write is an overload's lowering by a reading of the charger's own (`is_must_lower`; never a charger whose
      own reading cannot be used, `REASON_UNREAD_LOWERING`), and the charger is alone on the site (`sole_charger`,
      for the reason `lowering_fits_a` gives);
    * the next write is allowed within `RIDE_THROUGH_MAX_WAIT_S` (`wait_s`; 0 says the refusal is no wait that
      ends at a known time);
    * no earlier hold of this overload ends before that write (`held_until`: the end of the first hold's wait, kept
      until a pass finds the charger out of the overload), so a hold never runs past one write interval;
    * every phase of the site is read fresh by the site's own rules (`margins_a`, the site's `measured_margin_a`:
      `None` for a phase whose reading is stale, missing or unusable; `phase_age_s` within `max_age_s`) and is at or
      under the rating (`margins_a` + `safety_margin_a` >= 0);
    * the charger's own reading is known on every phase it draws on (`decision.basis`).

    Whether the charger carries no more than that, read from the charger itself, the charger's write path judges
    (`decide.balancing.refused_lowering`)."""
    if not sole_charger or not is_must_lower(decision) or decision.reason == REASON_UNREAD_LOWERING:
        return None
    if not 0.0 < wait_s <= RIDE_THROUGH_MAX_WAIT_S:
        return None
    if held_until is not None and now + wait_s > held_until + 1e-6:
        return None
    room_to_rating: dict[PhaseName, float] = {}
    for phase in site_phases:
        margin = margins_a.get(phase)
        age = phase_age_s.get(phase)
        if margin is None or not math.isfinite(margin) or age is None or age > max_age_s:
            return None
        room = margin + safety_margin_a
        if room < 0.0:
            return None
        room_to_rating[phase] = room
    fits: float | None = None
    for phase, basis in decision.basis.items():
        drawn = basis.measured_current_a
        if drawn is None or basis.measured_current_age_s is None or phase not in room_to_rating:
            return None
        cap = drawn + room_to_rating[phase]
        fits = cap if fits is None else min(fits, cap)
    return fits


def verdict_under_target(
    *,
    verdict: YieldVerdict,
    proposed: float | None,
    target_lowering: bool,
    ceiling_a: float | None,
    min_current_a: float,
) -> YieldVerdict | None:
    """The yield stepper's verdict as the import target allows it (`None`: the raw proposal goes as it is). A lowering
    the target made keeps only a stepper write lower still; otherwise a write above the proposal never goes above the
    target's ceiling for the charger (taken at it, whole amps down, or not at all where that is no step up or below the
    minimum)."""
    if target_lowering:
        if verdict.action == "write" and verdict.current_a is not None and proposed is not None and verdict.current_a < proposed:
            return verdict
        return None
    if verdict.action != "write" or verdict.current_a is None or proposed is None or verdict.current_a <= proposed:
        return verdict
    if ceiling_a is None or verdict.current_a <= ceiling_a:
        return verdict
    stepped = float(math.floor(ceiling_a))
    if stepped <= proposed or stepped < min_current_a:
        return None
    return replace(verdict, current_a=stepped, reaches_request=False)


def needs_target_ceiling(*, verdict: YieldVerdict, proposed: float | None, target_lowering: bool) -> bool:
    """Whether `verdict_under_target` reads the target's ceiling at all: a stepper write above the proposal that is not
    the target's own lowering."""
    return (
        not target_lowering
        and verdict.action == "write"
        and verdict.current_a is not None
        and proposed is not None
        and verdict.current_a > proposed
    )


def restores_target_lowering(
    *,
    budget_hour: object | None,
    held: tuple[object, float] | None,
    proposed: float | None,
    previous_setpoint: float | None,
) -> bool:
    """Whether a raise only gives back what the import target itself lowered this charger by this hour: no higher than
    the most it held it to (`held`, `(hour, amps)`) in the running hour (`budget_hour`)."""
    return (
        budget_hour is not None
        and held is not None
        and held[0] == budget_hour
        and proposed is not None
        and previous_setpoint is not None
        and previous_setpoint < proposed <= held[1]
    )


def battery_charge_a(
    phases: Sequence[PhaseName],
    estimated_headroom_a: Mapping[PhaseName, float | None],
    measured_margin_a: Mapping[PhaseName, float | None],
) -> float | None:
    """The battery's charge current per phase, the smallest across the charger's phases: the estimate's headroom gain
    over the measured margin; `None` when a phase has no usable estimate or there are no phases."""
    gains: list[float] = []
    for phase in phases:
        estimate = estimated_headroom_a.get(phase)
        margin = measured_margin_a.get(phase)
        if estimate is None or margin is None:
            return None
        gains.append(max(0.0, estimate - margin))
    return min(gains) if gains else None


@dataclass(frozen=True, slots=True)
class MagnitudeLowering:
    """A lowering on the current's magnitude: the setpoint and what it lowers from (`None`: no lowering)."""

    setpoint: float
    previous_setpoint: float | None
    ceiling: float | None

    @property
    def lowers(self) -> bool:
        return self.ceiling is not None and self.setpoint < self.ceiling


def magnitude_lowering(
    *,
    proposed: float,
    again_a: float,
    previous_setpoint: float | None,
    measured_a: float | None,
    on_charger: float | None,
) -> MagnitudeLowering:
    """The setpoint of an overload by |I| (`_async_apply_magnitude_lowering`): the lower of the decision's and the fresh
    one (`again_a`), never at or above what is on the charger (what was written, else the charger's highest reading).
    `on_charger` is the charger's reading above what was written: the setpoint then stays at or below what was written,
    and it is lowered from that reading."""
    setpoint = min(proposed, again_a)
    ceiling = previous_setpoint if previous_setpoint is not None else measured_a
    if on_charger is not None and previous_setpoint is not None:
        setpoint = min(setpoint, previous_setpoint)
        ceiling = previous_setpoint = on_charger
    return MagnitudeLowering(setpoint, previous_setpoint, ceiling)


@dataclass(frozen=True, slots=True)
class MagnitudeRaise:
    """A raise on the current's magnitude: what it is reckoned from (`base`) and the setpoint, `None` where the room
    is not known."""

    base: float
    setpoint: int | float | None


def magnitude_raise(
    *,
    drawn_a: float,
    previous_setpoint: float | None,
    rooms_a: Sequence[float | None],
    reserved_a: Sequence[float],
    proposed: float,
    again_a: float,
    floor_a: float,
) -> MagnitudeRaise:
    """The setpoint of a raise on the current's magnitude (`_async_apply_magnitude_raise`): from no more than was last
    written, within the room each phase's measured |I| leaves less what others' starts and writes have not drawn yet,
    never above the decision's or the fresh proposal; whole amps down at the charger's floor."""
    base = drawn_a if previous_setpoint is None else min(drawn_a, previous_setpoint)
    if any(room is None for room in rooms_a):
        return MagnitudeRaise(base, None)
    room = min(max(0.0, room - reserved) for room, reserved in zip(rooms_a, reserved_a))  # type: ignore[operator]
    return MagnitudeRaise(base, amps_at_floor(min(proposed, again_a, base + room) + 1e-9, floor_a))


def is_a_raise(setpoint: float, *, base: float, previous_setpoint: float | None) -> bool:
    """Whether `setpoint` raises the charge: above what it is reckoned from and above what was written."""
    return not (setpoint <= base or (previous_setpoint is not None and setpoint <= previous_setpoint))
