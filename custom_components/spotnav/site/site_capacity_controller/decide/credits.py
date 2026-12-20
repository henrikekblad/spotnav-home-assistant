"""The bookkeeping of start and raise credits and of the reservations on their way, as pure functions on the credits'
records (`StartCredit`, `RaiseCredit`, kept here so they need no Home Assistant): what each charger draws, what the
others began to draw since, how much of the site's rise a start or a raise is credited with, when a credit ends, the
current in force on a reading, and what a start may be given. `credits.py`, the mixin, keeps the tables, reads the
chargers and the clock, and calls these."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from ....const import DEFAULT_MIN_CURRENT_A
from ....core.electric import PHASE_V
from ...site_capacity import DirectPhaseMeasurement, PhaseName, PHASES, PhaseValue

#: One reservation: the amps on their way, the phases they go on, until when (seconds, as `_yield_now`).
Reservation = tuple[float, tuple[PhaseName, ...], float]


@dataclass(frozen=True, slots=True)
class StartCredit:
    """A charger just started: the amps it was given, when (`_yield_now` seconds), the site's current per phase
    just before, so only what the site rose by since is credited, and what every other charger drew per phase
    then (its own reading or its credit), so a rise that is theirs is not credited to this one too. `seq` orders
    starts of the same moment. `battery_w` is the home battery's power (W, positive while it charges) with that
    baseline, on a fresh reading, else `None`, and `battery_phase_a` its current per phase (A, positive while it
    charges) where the site reads it per phase, else `None`: what the battery stopped drawing since hides as much of
    the car's draw from the site's rise. `sent`: a start of ours (`reserve_start`), not a charge only seen beginning:
    the charger may not say it charges until its reports catch up (`start_report_lag_s`)."""

    amps: float
    since: float
    baseline_a: Mapping[PhaseName, float | None]
    others_a: Mapping[str, Mapping[PhaseName, float]]
    seq: int
    battery_w: float | None = None
    battery_phase_a: Mapping[PhaseName, float] | None = None
    sent: bool = False


@dataclass(frozen=True, slots=True)
class RaiseCredit:
    """A raise the regulator wrote to a charger already drawing: when (epoch seconds, as `_written_at`), every current
    written to the charger since, by any path, with when (`writes`, oldest first, the raise itself first), the site's
    current and the charger's own reading per phase just before the raise, and what every other charger drew per phase
    then, so only what the site rose by since, and not on their account, may be the car's
    (`_raise_credited_measurements`)."""

    at: float
    writes: tuple[tuple[float, float], ...]
    baseline_a: Mapping[PhaseName, float | None]
    delivered_a: Mapping[PhaseName, float]
    others_a: Mapping[str, Mapping[PhaseName, float]]


def drawn_a(
    measured: DirectPhaseMeasurement | None,
    phases: Sequence[PhaseName],
    credits: Sequence[Mapping[PhaseName, float]] = (),
) -> dict[PhaseName, float]:
    """What one charger draws per phase it uses: its own reading (nothing unknown counts as 0 A), or what a credit
    gave it where that is more."""
    return {
        phase: max(
            [
                0.0 if measured is None else (measured.get(phase).value or 0.0),
                *(credit.get(phase, 0.0) for credit in credits),
            ]
        )
        for phase in phases
    }


def others_rise_a(
    drawn: Mapping[str, Mapping[PhaseName, float]],
    others_then: Mapping[str, Mapping[PhaseName, float]],
    exclude: str,
    phase: PhaseName,
) -> float:
    """What the other chargers began to draw on `phase` since a credit began (what they draw now over what they drew
    then, never less than nothing each): theirs, not the credited charger's."""
    return sum(
        max(0.0, draw.get(phase, 0.0) - others_then.get(other, {}).get(phase, 0.0))
        for other, draw in drawn.items()
        if other != exclude
    )


def shows_car(values: Iterable[PhaseValue], idle_below_a: float) -> bool:
    """Whether a charger's own reading shows the car drawing on any of the phases read."""
    return any(value.value is not None and value.value >= idle_below_a for value in values)


def battery_fall_credit(
    credit: StartCredit,
    battery_now: tuple[float | None, Mapping[PhaseName, float] | None],
    site_a: Mapping[PhaseName, float | None],
    theirs_by_phase: Mapping[PhaseName, float],
    car_phases: tuple[PhaseName, ...],
    site_phases: tuple[PhaseName, ...] = PHASES,
) -> dict[PhaseName, float] | None:
    """What a just-started car drew per phase it uses, by the site's rise since the start and what the home battery
    stopped drawing since, where the battery changed; `None` where it cannot be said (no fresh battery reading at
    the start or now, a site phase unread), and the rise alone then counts.

    With the battery read per phase, each phase is credited its own rise plus its own fall. With its power alone
    nothing says on which phases it fell, and an equal split would credit a phase it is not on (a single-phase
    battery) with a fall that never was there. What the site shows whatever the split: the car draws the same on
    each phase it uses, so what it drew is the site's rise over every phase plus the battery's whole fall, shared
    over the car's phases. No phase is credited more than its own rise plus that whole fall, nor, where the battery
    began to draw more, more than its own rise."""
    before_w, before_phase = credit.battery_w, credit.battery_phase_a
    now_w, now_phase = battery_now
    if before_w is None or now_w is None:
        return None
    rises: dict[PhaseName, float] = {}
    for phase in site_phases:
        now_a, before_a = site_a.get(phase), credit.baseline_a.get(phase)
        if now_a is None or before_a is None:
            return None
        rises[phase] = now_a - before_a - theirs_by_phase.get(phase, 0.0)
    if before_phase is not None and now_phase is not None:
        return {phase: rises[phase] + before_phase[phase] - now_phase[phase] for phase in car_phases}
    fall_a = (before_w - now_w) / PHASE_V
    shared = (sum(rises.values()) + fall_a) / len(car_phases)
    return {phase: min(rises[phase] + max(0.0, fall_a), shared) for phase in car_phases}


def start_report_lag_s(report_interval_s: float, *, ack_s: float, life_s: float) -> float:
    """How long (s) after a start of ours its charger may still not say it charges while the car already draws: the
    time it has to answer the start (`ack_s`) and one report of its own after it (`report_interval_s`, its reading's
    cadence: a cloud polled every 30 s says "Charging" at the poll after the car took the current), never longer than
    the credit itself lasts (`life_s`)."""
    return min(life_s, ack_s + max(0.0, report_interval_s))


def start_credit_life_s(report_interval_s: float, *, ack_s: float, least_s: float, most_s: float) -> float:
    """How long (s) a start credit lasts: `least_s`, or, for a charger whose reports come further apart, the time to
    answer the start (`ack_s`) and two of its reports after it (its status, then its current on the next one), never
    longer than `most_s` (the start's reservation)."""
    return min(most_s, max(least_s, ack_s + 2.0 * max(0.0, report_interval_s)))


def start_credit_cap(given: Sequence[float], in_force: float | None) -> float:
    """The most a start is credited with on one phase: the least of what it was given (the start's amps, the current
    on record) and what was written in force on that phase's reading, never below nothing."""
    return max(0.0, min([*given, *([in_force] if in_force is not None and in_force > 0 else [])]))


def start_credit_a(
    *,
    value: PhaseValue,
    cap_a: float,
    now_a: float | None,
    before_a: float | None,
    theirs_a: float,
    battery_bound_a: float | None,
    idle_below_a: float,
) -> float | None:
    """A start's credit on one phase: the site's rise since the start less what the others began to draw (or the
    battery's bound where it changed), within `cap_a`; `None` where nothing is credited (a reading missing, a rise
    that is the house's flicker, or no more than the charger's own reading)."""
    if value.value is None or value.problem is not None or now_a is None or before_a is None:
        return None
    rise = now_a - before_a - theirs_a
    if battery_bound_a is not None:
        rise = battery_bound_a
    amps = min(cap_a, max(0.0, rise))
    if amps >= idle_below_a and amps > value.value:
        return amps
    return None


def written_at_reading(
    written: float | None, last_write: tuple[datetime, float, float | None] | None, reading_at: datetime | None
) -> float | None:
    """The last written current as a reading taken at `reading_at` shows it: the current in force before that write
    when it went out after the reading (`last_write` is `(at, amps, before)`; `None` when that is not known), else
    `written`."""
    if written is None or last_write is None or reading_at is None:
        return written
    at, amps, before = last_write
    if amps != written or at <= reading_at:
        return written
    return before


def raise_credit_begun(
    measured: DirectPhaseMeasurement | None, phases: Sequence[PhaseName] | None, idle_below_a: float
) -> dict[PhaseName, float] | None:
    """What a raised charger delivers per phase before the raise, where a raise may be credited: a charger drawing on
    every phase it uses, and on more than one (a single-phase charger's raise and a load on its phase look alike);
    `None` otherwise."""
    if measured is None or not phases or len(phases) < 2:
        return None
    delivered: dict[PhaseName, float] = {}
    for phase in phases:
        value = measured.get(phase)
        if value.value is None or value.problem is not None or value.value < idle_below_a:
            return None
        delivered[phase] = value.value
    return delivered


def raise_credit_writes(
    credit: RaiseCredit, last_written_a: float | None, written_at: float | None, now: float
) -> RaiseCredit | None:
    """`credit` with the charger's latest write added where it is new (what it was last given and when, now where the
    path did not say), `None` once nothing is known of what it was given (a start)."""
    if last_written_a is None:
        return None
    last_at, last_amps = credit.writes[-1]
    if written_at is not None and written_at > last_at:
        return replace(credit, writes=(*credit.writes, (written_at, float(last_written_a))))
    if last_written_a != last_amps:
        return replace(credit, writes=(*credit.writes, (max(now, last_at), float(last_written_a))))
    return credit


def raise_credit_in_force(credit: RaiseCredit, reading_at: float, settle_s: float) -> float | None:
    """What was on the charger, by the credit's writes, when a site reading was taken at `reading_at`, `None` before
    the raise. A raise counts on a reading taken after it; a lowering or a pause only on one taken more than
    `settle_s` after it (until then the current before it stays in force, as the site still shows it)."""
    in_force: float | None = None
    for at, amps in credit.writes:
        lowering = in_force is not None and amps < in_force
        if (reading_at - at > settle_s) if lowering else (at < reading_at):
            in_force = amps
    return in_force


def raise_reading_caught_up(
    values: Mapping[PhaseName, PhaseValue], credit: RaiseCredit, now: float, *, idle_below_a: float, catch_up_s: float
) -> bool:
    """Whether the charger's own reading ends a raise's credit: it had the time to show the raise (taken `catch_up_s`
    after it), or it shows nothing to go by (missing, unusable, idle, no age, no reading from before the raise)."""
    return any(
        value.value is None
        or value.problem is not None
        or value.value < idle_below_a
        or value.age_s is None
        or credit.delivered_a.get(phase) is None
        or now - min(value.age_s, value.age_s if value.report_age_s is None else value.report_age_s)
        >= credit.at + catch_up_s
        for phase, value in values.items()
    )


def last_lowered_at(writes: Sequence[tuple[float, float]]) -> float | None:
    """When the last write below an earlier one of the credit went out (a lowering made on the credit), else `None`."""
    return next(
        (
            at
            for index, (at, amps) in reversed(list(enumerate(writes)))
            if index > 0 and amps < max(earlier for _, earlier in writes[:index])
        ),
        None,
    )


def lowered_still_over(
    lowered_at: float | None,
    phases: Iterable[PhaseName],
    reading_at: Mapping[PhaseName, float],
    margins_a: Mapping[PhaseName, float | None],
    settle_s: float,
) -> bool:
    """Whether a lowering made on the credit is not shown by the site once it had the time: a phase read more than
    `settle_s` after it is still over the limit. The credit is then not the car's after all."""
    if lowered_at is None:
        return False
    return any(
        reading_at[phase] - lowered_at > settle_s and ((margin := margins_a.get(phase)) is not None and margin < 0.0)
        for phase in phases
    )


def raise_matches(
    steps: Mapping[PhaseName, float],
    rises: Mapping[PhaseName, float],
    *,
    phase_count: int,
    open_credits: int,
    idle_below_a: float,
    tolerance_a: float,
) -> bool:
    """Whether the site's rise is the car's raise: one raise open only, a step known on every phase the charger uses,
    each a real step, a rise of at least the step (less `tolerance_a`) on every phase, and no more than the step (plus
    it) on at least one."""
    return (
        open_credits == 1
        and len(steps) == phase_count
        and all(step >= idle_below_a for step in steps.values())
        and all(rises[phase] >= steps[phase] - tolerance_a for phase in steps)
        and min(rises[phase] - steps[phase] for phase in steps) <= tolerance_a
    )


def raise_credit_a(delivered_a: float, step_a: float, rise_a: float, reading_a: float | None) -> float | None:
    """A matched raise's credit on one phase: the reading before it plus the step the site shows (never more than the
    step), only where that is more than the charger's own reading now."""
    amps = delivered_a + min(step_a, max(0.0, rise_a))
    if reading_a is not None and amps > reading_a:
        return amps
    return None


def start_allowance_a(
    phases: Sequence[PhaseName],
    margins_a: Mapping[PhaseName, float | None],
    delivered: DirectPhaseMeasurement | None,
    written_a: float | None,
    reserved_a: Mapping[PhaseName, float],
) -> float | None:
    """What a start may be given on the room alone: the tightest phase's margin plus what the charger already delivers
    there (no more than `written_a` where that bounds it), less what others' starts and writes have not drawn yet,
    never below nothing; `None` where a margin is unknown."""
    allowances: list[float] = []
    for phase in phases:
        margin = margins_a.get(phase)
        if margin is None:
            return None
        own = 0.0 if delivered is None else (delivered.get(phase).value or 0.0)
        if written_a is not None:
            own = min(own, written_a)
        allowances.append(margin + own - reserved_a.get(phase, 0.0))
    return max(0.0, min(allowances))


def start_allowance_for_battery(allowance_a: float, *, minimum_a: float, start_needs_a: float) -> float:
    """A start's allowance while the home battery fills the fuse: the car's minimum (or a DC charger's start need), never
    more than the room."""
    return min(allowance_a, max(minimum_a, start_needs_a))


def start_needs_a(floor: object, need: object) -> float:
    """The least allowance a start of a charger whose floor is below 6 A (a DC charger) goes out at; 0 for any other
    charger, or one that cannot say."""
    if not all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in (floor, need)):
        return 0.0
    return float(need) if floor < DEFAULT_MIN_CURRENT_A else 0.0  # type: ignore[arg-type,operator]


def expired_reservations(table: Mapping[str, Reservation], now: float) -> list[str]:
    """The chargers whose reservation has run out."""
    return [other for other, (_amps, _phases, until) in table.items() if now >= until]


def undrawn_a(
    tables: Iterable[Mapping[str, Reservation]],
    delivered: Mapping[str, DirectPhaseMeasurement | None],
    exclude: str | None,
) -> dict[PhaseName, float]:
    """Per phase, what the reservations (but `exclude`'s) have not drawn yet, by each charger's own reading."""
    reserved: dict[PhaseName, float] = {}
    for table in tables:
        for other, (amps, phases, _until) in table.items():
            if other == exclude:
                continue
            reading = delivered.get(other)
            for phase in phases:
                drawn = 0.0 if reading is None else (reading.get(phase).value or 0.0)
                reserved[phase] = reserved.get(phase, 0.0) + max(0.0, amps - drawn)
    return reserved
