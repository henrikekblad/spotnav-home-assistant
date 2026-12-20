"""Load balancing's decisions on one charger (the shell: `execution/controller/balancing.py`): what a regulator write's
outcome means for the fuse, the refused lowering that becomes a stop, how that stop is told, the current a charge with
none on record is reckoned at, the safety gap, and the current put back when active control is turned off."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from ....core.clock import stamp_after_step_back
from ...charger_outcomes import (
    ASSIGN_NO_TARGET,
    ASSIGN_RATE_LIMITED,
    ASSIGN_READ_FAILED,
    ASSIGN_TARGET_UNAVAILABLE,
    ASSIGN_UNCONFIRMED,
    IN_EFFECT_OUTCOMES,
)
from ..const import (
    REGULATED_HELD,
    REGULATED_SHUT_DOWN,
    REGULATED_STOPPING,
    REGULATED_WROTE,
    RESTORE_FAILED,
    RESTORE_NO_AUTHORITATIVE_CURRENT,
    RESTORE_NOT_NEEDED,
    RESTORE_RESTORED,
)
from .answers import CurrentRestore, RegulatedWrite

#: A refused write's outcomes that already say the charger cannot be read now (its current unreadable, no target, the
#: target unavailable, a must-lower not read back in time): a refused lowering then stops without reading again.
UNREADABLE_OUTCOMES: frozenset[str] = frozenset(
    {ASSIGN_READ_FAILED, ASSIGN_NO_TARGET, ASSIGN_TARGET_UNAVAILABLE, ASSIGN_UNCONFIRMED}
)


def below_floor(amps: float, running_min_current_a: float) -> bool:
    """Whether the regulator's proposal is below the charger's floor (its running minimum on a DC charger): no valid
    pilot current exists there, so the only way to give the car less is a pause."""
    return amps < running_min_current_a - 1e-9


@dataclass(frozen=True, slots=True)
class WriteJudgement:
    """What one regulator write's outcome means: an answer now (`answer`), or a refused lowering the fuse needs
    (`answer is None`), to be judged against what the charger carries (`refused_lowering`). `read_carried` says
    whether that is to be read from the charger first: a refusal that already says the charger cannot be read
    stops without reading again."""

    answer: RegulatedWrite | None
    read_carried: bool = False


def judge_regulated_write(outcome: str, *, must_lower: bool, confirm: bool) -> WriteJudgement:
    """Judge a regulator write's `outcome` (`must_lower`: an overload or a reduction in the protection band;
    `confirm`: a must-lower on a path that reads it back, where an unconfirmed write counts as a refusal).

    * a stop on its way, or a controller shut down, holds (nothing more goes out);
    * a write in effect (not an unconfirmed one that had to be confirmed) is written;
    * any other refusal holds, unless the fuse needs the lowering: that refusal is judged further."""
    if outcome == REGULATED_STOPPING:
        # A stop is on its way: it gives the car less than any current would, and a current written while it lands
        # would lift it on a charger that pauses by its limit.
        return WriteJudgement(RegulatedWrite(REGULATED_HELD, REGULATED_STOPPING, False))
    if outcome == REGULATED_SHUT_DOWN:
        return WriteJudgement(RegulatedWrite(REGULATED_HELD, REGULATED_SHUT_DOWN, False))
    if outcome in IN_EFFECT_OUTCOMES and not (confirm and outcome == ASSIGN_UNCONFIRMED):
        return WriteJudgement(RegulatedWrite(REGULATED_WROTE, outcome, True))
    if not must_lower:
        return WriteJudgement(RegulatedWrite(REGULATED_HELD, outcome, False))
    return WriteJudgement(None, read_carried=outcome not in UNREADABLE_OUTCOMES)


def carried_a(present_a: float | None, last_written_a: float | None) -> float | None:
    """The highest current the charger may carry, for a refused lowering: what it reports itself (`present_a`), with
    the last accepted write counted too (it may still land); `None` when it reports nothing (that is a stop)."""
    if present_a is None:
        return None
    return present_a if last_written_a is None else max(present_a, last_written_a)


@dataclass(frozen=True, slots=True)
class RefusedLowering:
    """A must-lower write the charger refused: held (`stop` false: already at or below what the fuse needs), or
    stopped for safety. `note_interval_stop`: a DC charger's 10 s write interval made it, counted for the tester's
    report; `rate_limited`: the charger's rate limit made it, kept some days so load balancing keeps room free."""

    stop: bool
    note_interval_stop: bool = False
    rate_limited: bool = False


def refused_lowering(
    amps: float, carried: float | None, *, outcome: str, power_control: bool, fits_a: float | None = None
) -> RefusedLowering:
    """The refused must-lower rule: the charge is **stopped** unless what the charger carries is known and the proposal
    is not below it, or what it carries fits the fuse (`fits_a`); nothing slower than a stop can be trusted to protect
    the fuse. `carried` is what the charger itself reports (`carried_a`), never the request on record; `None` (unknown,
    unreadable) is a stop. `fits_a`: the most the charger may carry with the fuse's own margin kept, given for a
    lowering into a rate-limited charger's write margin (`RegulatorDecision.fuse_room_a`), or for an overload's lowering
    the most it may carry with every phase within the fuse's own rating (`site_capacity_controller.decide.overload.
    ride_through_fits_a`): a charger carrying no more keeps the site under the fuse until its next write, so the
    lowering waits for it (held, tried again)."""
    rate_limited = outcome == ASSIGN_RATE_LIMITED
    # `fits_a` holds only a lowering the charger's own write interval refused: any other refusal is no write margin.
    fits = fits_a is not None and rate_limited and carried is not None and carried <= fits_a + 1e-9
    if carried is not None and (amps >= carried or fits):
        return RefusedLowering(False)
    return RefusedLowering(True, note_interval_stop=rate_limited and power_control, rate_limited=rate_limited)


RegulatedStopTold = Literal["already_paused", "pause", "dc_interval", "safety"]


def regulated_stop_told(code: str, cause: str | None, *, paused: bool, power_control: bool) -> RegulatedStopTold:
    """How load balancing's stop is told: a pause while balancing already holds the charge is that pause again (a
    debug line), a pause is balancing doing its work (info), a DC charger's write interval is the fail-safe (info),
    any other safety stop, a current the charger would not take, is a warning."""
    if code == "pause":
        return "already_paused" if paused else "pause"
    if code == "safety_stop" and cause == ASSIGN_RATE_LIMITED and power_control:
        return "dc_interval"
    return "safety"


@dataclass(frozen=True, slots=True)
class AssumedCurrent:
    """The current load balancing reckons a charge with none on record at, and why (for the log)."""

    amps: int
    why: str


def assumed_balancing_current(
    *,
    setting_amps: int | None,
    plan_amps: int | None,
    assumed_a: int,
    limit_max_a: float | None,
    floor_a: float,
) -> AssumedCurrent:
    """The current a running charge with no current on record is reckoned at: the charging current the person set,
    else the plan's, else `assumed_a`; never above the current-limit entity's maximum (`limit_max_a`) when that is a
    usable one (at least `floor_a`)."""
    amps, why = setting_amps, "the charging current set"
    if amps is None and plan_amps is not None:
        amps, why = plan_amps, "the plan's current"
    if amps is None:
        amps, why = assumed_a, f"{assumed_a} A"
    if limit_max_a is not None and floor_a <= limit_max_a < amps:
        # Never reckoned above what the charger can take, whichever current it came from.
        amps, why = int(limit_max_a), "the current limit's maximum"
    return AssumedCurrent(amps, why)


def safety_gap_running(
    *, held_for_safety: bool, safety_stopped_at: datetime | None, now: datetime, gap_s: float
) -> bool:
    """Whether the charge balancing holds back was stopped for safety less than `gap_s` ago: its resume is refused
    until then. A stop stamped after now (the system clock stepped back) has not served its gap: the charge stays held
    until the clock reaches the stamp and the gap after it (the core's rule, `core/ownership._balancing_resume`), and
    one stamped further ahead than the gap counts as stamped now once seen so for a minute
    (`core/clock.stamp_after_step_back`, kept by the runner: the hold lasts one gap from the settled step)."""
    if not held_for_safety or safety_stopped_at is None:
        return False
    since = (now - (stamp_after_step_back(safety_stopped_at, now, gap_s) or safety_stopped_at)).total_seconds()
    return since < gap_s


def restore_unavailable(code: str, *, target: int | None, lowered_by_balancing: bool) -> CurrentRestore:
    """The restore on a charger SpotNav cannot write (`code`: no OCPP target, no current control): nothing to do when
    balancing never lowered it, else a failure the person must see."""
    return CurrentRestore(
        RESTORE_NOT_NEEDED if not lowered_by_balancing else RESTORE_FAILED,
        None if not lowered_by_balancing else code,
        None,
        target,
    )


def restore_before_write(
    *, target: int | None, actual: int | None, lowered_by_balancing: bool
) -> CurrentRestore | None:
    """The restore's answer before any write, from the authoritative current (`target`) and what the charger carries
    (`actual`, read from it), or `None` when it is to be written:

    * nothing authoritative to return to: a failure if balancing may have lowered it, else nothing to restore;
    * the charger already carries it, or something higher balancing never wrote: not needed, not ours to change;
    * unreadable and never lowered by balancing: unproven either way, and writing it is not ours to do."""
    if target is None:
        return CurrentRestore(
            RESTORE_FAILED if lowered_by_balancing else RESTORE_NOT_NEEDED,
            RESTORE_NO_AUTHORITATIVE_CURRENT if lowered_by_balancing else None,
            actual,
            None,
        )
    if actual is not None and actual == target:
        return CurrentRestore(RESTORE_NOT_NEEDED, None, actual, target)
    if actual is not None and actual > target and not lowered_by_balancing:
        return CurrentRestore(RESTORE_NOT_NEEDED, None, actual, target)
    if actual is None and not lowered_by_balancing:
        return CurrentRestore(RESTORE_FAILED, ASSIGN_READ_FAILED, None, target)
    return None


def restore_after_write(outcome: str, *, actual: int | None, target: int) -> CurrentRestore:
    """The restore's answer from its verified write, one rule for OCPP and an adapter: restored when the charger
    carries it (`assigned`, or `unchanged`: it already did), else failed with the write's code (an `unconfirmed` write
    too: the read-back did not show it)."""
    if outcome in IN_EFFECT_OUTCOMES and outcome != ASSIGN_UNCONFIRMED:
        return CurrentRestore(RESTORE_RESTORED, None, actual, target)
    return CurrentRestore(RESTORE_FAILED, outcome, actual, target)
