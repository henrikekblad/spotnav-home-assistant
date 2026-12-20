"""Best-effort load-balancing decisions: the current a charger would be given.

Pure decision logic on top of the verified measurements in
`site/site_capacity.py`; nothing here calls a Home Assistant service. The
decisions are acted on by `SiteCapacityController._async_apply_active_control`,
which needs `ACTIVE_CONTROL_READY` and the site's `CONF_ACTIVE_CONTROL_ENABLED`
opt-in, and re-checks live readings first (`decision_still_applyable`).

A phase is decided on with the full rules only where its import/export direction is known
(`SiteCapacityResult.phase_direction_source`): derived mode's signed active power on every phase, or
on a direct site a signed current whose sign the controller confirmed against the meter's total grid
power. Elsewhere `decide_charging_current` gives `phase_direction_unknown`, and a charger in a charge
is decided on the measured magnitude alone (`magnitude_decision`): a phase over the limit by |I|
lowers it to the room |I| leaves, and a charger below its request is raised within that room, since a
raise of d on a phase reading |I| gives at most |I| + d whichever way the phase flows. Only a
lowering that is not an overload needs the direction. A direct site's signed current stands in
for active power as `I x PHASE_V` and goes through the same rules and
thresholds; since |I| also carries any reactive part, a decrease there additionally keeps the
triangle-inequality worst case `|net| + drop` within the ceiling.

Per phase:

- Increase: capped by the uncredited margin (`measured_margin_a`, |net|), or where the direction
  is known by the worst case on the signed rest of the site (`phase_signed_margin_a`).
- Decrease: the risky direction, since reducing import raises net current
  magnitude when the site nets to export. Allowed only for net import, with
  `delta_w <= help_margin_factor * total` and a run of consistent-sign
  readings. This is an active-power check only; reactive power and desync are
  not modelled.
- Active overload (margin negative) is checked first. Import overload proposes
  a lower current directly; export or unclear overload yields `None`.
- A charger that takes a current write only every so often and was stopped for it in the last days
  (`rate_limit_margin_a`) keeps room free with each write: a raise stops that short of the room, an overload's lowering goes that much further, never
  below its minimum where the fuse alone allows it, so a house step until its next write needs no stop. A larger step
  still stops the charge, unless the site stays within the fuse's own rating until that write (the site's
  `decide.overload.ride_through_fits_a`).

Outcomes stay distinct: a legal setpoint (`0` or `>= min_current_a`), a
confident pause (`0.0`, `_legalize_or_pause`), and `None` for "no reliable
action" (never just because a computed value was small).

A charger whose own reading cannot be used (missing, unknown, on one phase only, or unchanged for longer than the
maximum age) gets no decision (`charger_measurement_unusable`), except while the site's own measurement shows an
overload on a phase it draws on and its charge runs or may run: it is then lowered to its minimum
(`UNREAD_LOWERING_REASON`), a switch-only one paused whole (`unread_lowering`). A charger known to be idle is left
alone, and so is one with no reading configured at all.

A site whose measurement is lost (`measurement_lost`) decides nothing, and no decision may be written
on it (`applyability_failure`). Once it has been lost for `MEASUREMENT_LOST_GRACE_S` the controller
steps every charger it governs that draws above its minimum to that minimum
(`MEASUREMENT_LOST_REASON`): a lowering, which needs no headroom proof, never a pause.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Collection, Literal, Mapping, Sequence

from .site_capacity import (
    PHASES,
    allocation_order,
    charger_order_key,
    ChargerRequest,
    DirectPhaseMeasurement,
    PhaseName,
    PhaseUnusableReason,
    PhaseValue,
    round_down_to_step,
    SiteCapacityResult,
)


# Direction of a phase's total signed active power relative to a zero band.
DirectionClass = Literal["net_import", "net_export", "near_zero"]

# Every reason reported for a phase or a whole charger.
RegulatorReason = Literal[
    # The site has no known import/export direction on a phase the charger may draw on: a direct site
    # whose currents carry no sign, or whose sign is not yet confirmed against the meter's total.
    "phase_direction_unknown",
    # A direct site's charge that started while the direction was unknown: its current stays the sun's
    # (or nobody's) to write until it ends, even once confirmed (`SiteCapacityController`).
    "phase_direction_unknown_at_charge_start",
    # A direct site's charge on a phase whose direction is not known (never confirmed, or lost meanwhile),
    # whoever started it: a phase it draws on is over the limit by |I|, so it is lowered to the room |I|
    # leaves (`magnitude_overload_lowering`).
    "lowering_overload_on_current_magnitude_direction_unknown",
    # The same charge below its request with no phase over: raised within the room the measured |I| leaves on
    # every phase it draws on, never above the request (`magnitude_decision`). Safe whichever way a phase flows:
    # a raise of d gives at most |I| + d.
    "increase_within_room_on_current_magnitude_direction_unknown",
    # No longer given (`phase_direction_unknown` replaced it); kept so older diagnostics still read.
    "derived_mode_required",
    "requested_current_unknown",
    "charger_phase_wiring_unknown",
    "charger_measurement_unusable",
    # The charger's own reading cannot be used, its charge runs or may run, and the site's own measurement shows an
    # overload on a phase it draws on: lowered to its minimum, as nothing says what it draws (`unread_lowering`). The
    # controller stops the charge if the overload does not end with that.
    "charger_unread_lowered_to_minimum_for_overload",
    "phase_measurement_unusable",
    "no_change_requested",
    "increase_within_safe_uncredited_margin",
    # An increase asked on a derived phase whose active power sits still and counts as fresh only on its voltage,
    # reactive or apparent power (`phase_signed_active_power_held_still`): a still value is trusted for holding and
    # lowering, never for raising, so the charger keeps its current until the phase's power changes again.
    "held_still_no_raise",
    "decrease_confirmed_safe",
    "decrease_would_increase_net_current_kept_unchanged",
    "near_zero_crossing_kept_unchanged",
    "insufficient_consecutive_confirmation_kept_unchanged",
    "decrease_margin_exceeded_kept_unchanged",
    "reducing_current_due_to_active_import_overload",
    "active_export_overload_no_reliable_action",
    "active_overload_direction_unclear_no_reliable_action",
    # Ceiling fell between 0 and `min_current_a`: an explicit pause (0.0).
    "paused_safe_current_below_charger_minimum",
    # A sibling on a shared phase was undetermined (only `allocate_regulator_decisions`).
    "shared_phase_blocked_by_another_chargers_undetermined_decision",
    # The site's measurement has been lost for `MEASUREMENT_LOST_GRACE_S`: the charger is stepped to its
    # minimum until it is back (only `SiteCapacityController`, never `decide_charging_current`).
    "site_measurement_lost_held_at_minimum",
    # A charger that can only be switched on and off draws on a phase over the limit on a net import: paused whole,
    # as nothing slower can lower it (`decide_switched_load`).
    "switched_load_paused_for_import_overload",
    # The site's import target (`site/import_target.py`) lowers a charger the fuse would give more: to what the hour's
    # budget leaves it, never below its minimum, and never further than keeps each phase it draws on an import (only
    # `SiteCapacityController._hold_to_import_target`, never `decide_charging_current`). A lowering, not an overload.
    "import_target_held",
    # The same, once the hour can no longer end at or under the target with the charger at its minimum: paused (0.0)
    # until the next clock hour.
    "import_target_paused",
]

# Decisions in which the fuse is in danger *now*: a write the charger cannot take in time must then
# stop the charge (`ChargingController.async_apply_regulated_current`), not wait.
MUST_LOWER_REASONS = frozenset({"reducing_current_due_to_active_import_overload"})

# The decisions on the measured magnitude alone, for a charge on a phase whose direction is not known
# (`magnitude_decision`); the controller writes them on their own path, which needs no signed power.
MAGNITUDE_LOWERING_REASON: RegulatorReason = "lowering_overload_on_current_magnitude_direction_unknown"
MAGNITUDE_RAISE_REASON: RegulatorReason = "increase_within_room_on_current_magnitude_direction_unknown"
# A charger whose own reading cannot be used, lowered to its minimum for an overload the site's measurement shows
# (`unread_lowering`); the controller writes it on its own path, which reads nothing from the charger.
UNREAD_LOWERING_REASON: RegulatorReason = "charger_unread_lowered_to_minimum_for_overload"
# The reasons a charger is held under where its direction is not known; a charge so held is decided on the
# magnitude (`magnitude_decision`), and a charge paused on it is resumed as any balancing pause is.
DIRECTION_UNKNOWN_REASONS = frozenset({"phase_direction_unknown", "phase_direction_unknown_at_charge_start"})

# Within this band (W) of zero net power a sign-based prediction is not trusted.
DEFAULT_ZERO_MARGIN_W = 500.0

# Fraction of the theoretical `delta_w <= 2 * total` bound a reduction must stay within.
DEFAULT_HELP_MARGIN_FACTOR = 0.5

# Consecutive consistent readings required to confirm a reduction (guards against desync).
DEFAULT_MIN_CONSECUTIVE_CONFIRMATIONS = 3

# A charger that takes a current write only every so often (its policy's `min_interval_s`, 10 s on a local Alfen or
# Peblar, 60 s on a cloud one) cannot be lowered while that interval runs: a house load that steps up right after a
# write overloads the fuse, and the lowering the fuse then needs is refused, so the charge is stopped (`safety_stop:
# rate_limited`, `ChargingController.async_apply_regulated_current`) unless it may wait for the next write within the
# fuse's own rating (`decide/balancing.py` `refused_lowering`). Where such a stop has happened to a charger within the
# last `RATE_LIMIT_MARGIN_DAYS` (`ChargingController.rate_limited_stop_at`, kept through restarts, set again by each
# new stop), each of its writes keeps room free on every phase it draws on, so a house step within it fits until the
# next write is allowed and lowers the charger then; a larger one still stops the charge (the fuse rules are never
# weaker). A charger never so stopped charges exactly as before (no margin). The margin is no fuse protection (the stop
# is): it only makes that stop rarer, and costs the charger its current whenever the fuse, not the request, holds it.
# The room grows with how long the charger stays locked: `RATE_LIMIT_MARGIN_MIN_W` (1.5 A at 230 V) for an interval of
# `RATE_LIMIT_MARGIN_SHORT_S` or less, linearly up to `RATE_LIMIT_MARGIN_W` (3.0 A) at `RATE_LIMIT_MARGIN_LONG_S` and
# more. The first figures (500 W up to 1500 W, a kettle's element, for a week) were reasoned, not measured; these come
# from a field review of minute data (plans/write_margin_review_2026-12-19.md): most house steps are some 3 A, the
# first 1-3 A of margin removes most stops, and each ampere above it cost about an ampere of mean charging current
# while the large steps (7-15 A) got past any margin a charge could afford.
RATE_LIMIT_MARGIN_W = 690.0
RATE_LIMIT_MARGIN_MIN_W = 345.0
RATE_LIMIT_MARGIN_SHORT_S = 10.0
RATE_LIMIT_MARGIN_LONG_S = 60.0
# The margin is kept only where the interval is at least this long: a shorter one lets the next pass lower in time.
RATE_LIMIT_MARGIN_FROM_S = 5.0
# How long after a charger's last `safety_stop: rate_limited` its writes keep the margin.
RATE_LIMIT_MARGIN_DAYS = 3.0


def rate_limit_margin_w(min_interval_s: float) -> float:
    """The room (W per phase) a write keeps free on a charger with this least interval, once it has had a
    rate-limited stop (`RATE_LIMIT_MARGIN_MIN_W` up to `RATE_LIMIT_MARGIN_W`, linear in the interval); 0 under
    `RATE_LIMIT_MARGIN_FROM_S`."""
    if not min_interval_s >= RATE_LIMIT_MARGIN_FROM_S:
        return 0.0
    share = (min_interval_s - RATE_LIMIT_MARGIN_SHORT_S) / (RATE_LIMIT_MARGIN_LONG_S - RATE_LIMIT_MARGIN_SHORT_S)
    share = min(1.0, max(0.0, share))
    return RATE_LIMIT_MARGIN_MIN_W + share * (RATE_LIMIT_MARGIN_W - RATE_LIMIT_MARGIN_MIN_W)


def rate_limit_margin_active(last_stop_at: datetime | None, now: datetime) -> bool:
    """Whether a charger's last rate-limited stop (`None`: never) is recent enough for the margin."""
    return last_stop_at is not None and timedelta(0) <= now - last_stop_at < timedelta(days=RATE_LIMIT_MARGIN_DAYS)


def rate_limit_margin_a(
    min_interval_s: float,
    *,
    last_stop_at: datetime | None,
    now: datetime,
    confirms_must_lower: bool = False,
    phase_v: float = 230.0,
) -> float:
    """The room (A per phase) a write to this charger keeps free (`rate_limit_margin_w`): 0 without a rate-limited
    stop in the last `RATE_LIMIT_MARGIN_DAYS`, and for a path whose must-lower write the rate limit never holds back
    (`confirms_must_lower`: OCPP's `ChangeConfiguration`, read back instead)."""
    if confirms_must_lower or phase_v <= 0 or not rate_limit_margin_active(last_stop_at, now):
        return 0.0
    return rate_limit_margin_w(min_interval_s) / phase_v

# How long (s) the site's measurement may stay lost on a phase a charger may draw on before load balancing steps
# that charger to its minimum current. A reading is stale only once older than the maximum age (120 s by default),
# so this comes on top of it; the site is recomputed every 30 s, so it spans two of those ticks: a meter's
# integration reloading, or one reading arriving late, moves no charger, and the house is left unwatched at a
# charger's full current for some three and a half minutes at most, well within what a fuse takes at the overload
# a house's own loads can add.
MEASUREMENT_LOST_GRACE_S = 60.0

MEASUREMENT_LOST_REASON: RegulatorReason = "site_measurement_lost_held_at_minimum"

# A switch-only charger reading less than this on every phase it uses has nothing to shed: it is not drawing.
SWITCHED_DRAWING_FROM_A = 1.0


@dataclass(frozen=True, slots=True)
class PhaseDecisionBasis:
    """Every measurement one phase's decision was built on, kept for diagnostics."""

    signed_active_power_w: float | None
    signed_active_power_age_s: float | None
    measured_current_a: float | None
    measured_current_age_s: float | None
    requested_current_a: float | None
    direction: DirectionClass | None
    confirmed_direction: DirectionClass | None


@dataclass(frozen=True, slots=True)
class RegulatorDecision:
    """One charger's decision: the proposed current, or `None` when unsupportable."""

    proposed_current_a: float | None
    reason: RegulatorReason
    limiting_phase: PhaseName | None
    basis: Mapping[PhaseName, PhaseDecisionBasis] = field(default_factory=dict)
    # Made on the import-overload path (a phase over the limit on a net import), whatever the reason says: a
    # lowering, or the pause it was legalised to below the charger's minimum. Applied like `MUST_LOWER_REASONS`
    # (`is_import_overload`).
    overload: bool = False
    # Held at its minimum, not paused, in an import overload because a switch-only charger on a phase it shares is
    # paused for the rest (`allocate_regulator_decisions`): paused after all if that pause cannot be sent.
    pause_if_switched_pause_fails: bool = False
    # The phases over the limit on the headroom this decision was made on (the site's, or what the chargers decided
    # before it left): each of them asks for the cut on its own reckoning, not only the limiting one.
    overloaded_phases: frozenset[PhaseName] = frozenset()
    # On an increase not overloaded (`increase_within_safe_uncredited_margin` on every phase the charger draws on): the
    # most it may carry with the fuse's own margin kept, on the tightest of those phases (`increase_cap_a`), the room a
    # rate-limited charger's write keeps free (`write_margin_a`) not left out. A charger set at or under it stays under
    # the fuse at its full setting on this reading: a lowering into the write margin is no fuse matter, so a write the
    # charger's interval refuses may wait for its next write (`ChargingController.async_apply_regulated_current`).
    # `None` for every other decision.
    fuse_room_a: float | None = None


def is_import_overload(decision: RegulatorDecision) -> bool:
    """Whether `decision` lowers (or pauses) a charger for an import overload: its reason is in
    `MUST_LOWER_REASONS`, or it came from the overload path and was legalised to a pause (`overload`)."""
    return decision.reason in MUST_LOWER_REASONS or decision.overload


def classify_direction(signed_power_w: float | None, zero_margin_w: float) -> DirectionClass | None:
    """One phase's direction, or `None` if unknown; `zero_margin_w` is the near-zero band."""
    if signed_power_w is None:
        return None
    if abs(signed_power_w) <= zero_margin_w:
        return "near_zero"
    return "net_import" if signed_power_w > 0 else "net_export"


def confirmed_direction(
    recent_directions: Sequence[DirectionClass | None], min_consecutive: int
) -> DirectionClass | None:
    """The direction shared by the last `min_consecutive` entries, else `None`."""
    if min_consecutive <= 0 or len(recent_directions) < min_consecutive:
        return None
    window = recent_directions[-min_consecutive:]
    first = window[0]
    if first is None:
        return None
    if any(entry != first for entry in window):
        return None
    return first


def reading_unusable(measured: PhaseValue, max_age_s: float) -> bool:
    """Whether a charger's own reading of one phase cannot be decided on: no value, a problem, an unknown age, or
    unchanged for longer than `max_age_s`."""
    return (
        measured.value is None
        or measured.problem is not None
        or measured.age_s is None
        or measured.age_s > max_age_s
    )


def unread_lowering(
    *,
    site_result: SiteCapacityResult,
    request: ChargerRequest,
    phases: Sequence[PhaseName],
    max_age_s: float,
    zero_margin_w: float = DEFAULT_ZERO_MARGIN_W,
    direction_known: bool = True,
) -> RegulatorDecision | None:
    """The decision for a charger whose own reading cannot be used on a phase it draws on, while the site's own
    measurement shows an overload there; `None` where it is left alone (the caller then gives no decision).

    Lowered to its minimum (`UNREAD_LOWERING_REASON`): nothing says what it draws, so nothing between its minimum and
    what it carries can be reckoned. A charger that can only be switched is paused whole, under the reason its
    overload's pause always has. Judged on the site's own margins, never on what other chargers gave up before it in
    the same pass, and its own relief is counted as nothing for them (`_Allocator.decide`).

    Left alone: a charger that asks for nothing (off, with no start on its way), one known to be idle
    (`ChargerRequest.known_idle`), a site reading that cannot be used on a phase it draws on, and no phase over the
    limit. Where the direction is known (`direction_known`) the overload must be a net import, as for any charger, and
    a charger paused whole must have room for all it asks for on a phase that nets to export (taking it off adds that
    much there at most). A charger whose current is set always gets the decision while a phase is over on import:
    the controller judges the step and the later stop against such a phase's room apart
    (`decide.overload.unread_fits_export`), and holds the charger where it is, said once, rather than leave the
    overload with no decision. Where it is not known, a phase over by |I| counts unless it is known now to export, as for any
    charge decided on the magnitude (`magnitude_overload_lowering`)."""
    requested = request.requested_current_a
    if request.known_idle or requested is None or requested <= 0.0:
        return None
    over: dict[PhaseName, float] = {}
    basis: dict[PhaseName, PhaseDecisionBasis] = {}
    for phase in phases:
        margin = site_result.measured_margin_a.get(phase)
        if margin is None:
            return None
        signed_w = site_result.phase_signed_active_power_w.get(phase)
        signed_age = site_result.phase_signed_active_power_age_s.get(phase)
        direction: DirectionClass | None = None
        if direction_known:
            if (
                signed_w is None
                or site_result.phase_signed_active_power_reason.get(phase) is not None
                or signed_age is None
                or signed_age > max_age_s
            ):
                return None
            direction = classify_direction(signed_w, zero_margin_w)
            if margin < 0.0 and direction != "net_import":
                return None
            if request.switch_only and direction == "net_export" and margin < requested:
                return None
            if margin < 0.0:
                over[phase] = margin
        else:
            exporting = bool(site_result.phase_direction_source.get(phase)) and (signed_w or 0.0) < 0.0
            if margin < 0.0 and not exporting:
                over[phase] = margin
            signed_w = signed_age = None
        measured = None if request.measured_current_a is None else request.measured_current_a.get(phase)
        # Only a reading that can be used stands in the basis: an old value is not what the charger draws.
        usable = measured is not None and not reading_unusable(measured, max_age_s)
        basis[phase] = PhaseDecisionBasis(
            signed_active_power_w=signed_w,
            signed_active_power_age_s=signed_age,
            measured_current_a=measured.value if usable and measured is not None else None,
            measured_current_age_s=measured.age_s if usable and measured is not None else None,
            requested_current_a=requested,
            direction=direction,
            confirmed_direction=None,
        )
    if not over:
        return None
    limiting_phase = min(over, key=lambda phase: over[phase])
    if request.switch_only:
        reason: RegulatorReason = (
            "switched_load_paused_for_import_overload" if direction_known else MAGNITUDE_LOWERING_REASON
        )
        return RegulatorDecision(
            0.0, reason, limiting_phase, basis, overload=direction_known, overloaded_phases=frozenset(over)
        )
    return RegulatorDecision(
        float(request.min_current_a),
        UNREAD_LOWERING_REASON,
        limiting_phase,
        basis,
        overload=direction_known,
        overloaded_phases=frozenset(over),
    )


def _legalize_or_pause(
    proposed: float, min_current_a: float, natural_reason: RegulatorReason
) -> tuple[float, RegulatorReason]:
    """Turn a computed ceiling strictly between 0 and `min_current_a` into a pause."""
    if 0.0 < proposed < min_current_a:
        return 0.0, "paused_safe_current_below_charger_minimum"
    return proposed, natural_reason


def increase_cap_a(
    current_a: float,
    safe_uncredited_headroom_a: float,
    *,
    signed_increase_headroom_a: float | None,
    increase_reserved_a: float,
) -> float:
    """The most a charger drawing `current_a` may be given on one phase that is not overloaded, the fuse's own margin
    kept and before any write margin: capped by the worst case of the new draw. Where the direction is known that
    judges the signed rest of the site (export leaves room); otherwise the charger is additive on |net|. Room another
    writer was given and has not drawn yet (`increase_reserved_a`) is not given again."""
    increase_headroom = (
        safe_uncredited_headroom_a
        if signed_increase_headroom_a is None
        else max(safe_uncredited_headroom_a, signed_increase_headroom_a)
    )
    return current_a + max(0.0, increase_headroom - increase_reserved_a)


def _decide_phase(
    *,
    safe_uncredited_headroom_a: float | None,
    signed_increase_headroom_a: float | None = None,
    signed_active_power_w: float | None,
    signed_active_power_age_s: float | None,
    signed_active_power_reason: PhaseUnusableReason | None,
    voltage_v: float | None,
    requested_current_a: float,
    measured_current: PhaseValue,
    confirmed_dir: DirectionClass | None,
    max_age_s: float,
    zero_margin_w: float,
    help_margin_factor: float,
    min_current_a: float,
    direction_from_current: bool = False,
    increase_reserved_a: float = 0.0,
    held_still: bool = False,
    write_margin_a: float = 0.0,
    assigned_current_a: float | None = None,
) -> tuple[float | None, RegulatorReason]:
    """One phase's decision; see the module docstring for the rules. `held_still`: the phase's active power sits
    still and counts as fresh on another reading of the phase only: no increase on it (`held_still_no_raise`).
    `write_margin_a`: the room a rate-limited charger's write keeps free (`rate_limit_margin_a`), left out of a raise
    and added to a lowering for an overload, never below the charger's minimum where the fuse alone allows it.
    `assigned_current_a`: what the charger was last set to (`ChargerRequest.assigned_current_a`), `None` where not
    known: where the margin leaves no raise, the charger is held at that setting, never above what the fuse alone
    allows, rather than at its draw rounded down (a car draws under its setting, and each such write took an ampere
    off it)."""
    if (
        measured_current.value is None
        or measured_current.problem is not None
        or measured_current.age_s is None
        or measured_current.age_s > max_age_s
    ):
        return None, "charger_measurement_unusable"
    current = measured_current.value

    if (
        signed_active_power_w is None
        or signed_active_power_reason is not None
        or signed_active_power_age_s is None
        or signed_active_power_age_s > max_age_s
    ):
        return None, "phase_measurement_unusable"
    if safe_uncredited_headroom_a is None:
        return None, "phase_measurement_unusable"

    # Active overload: checked before comparing with the requested current, so a
    # "no change" or decrease is never reported as fine while over the fuse.
    if safe_uncredited_headroom_a < 0.0:
        direction = classify_direction(signed_active_power_w, zero_margin_w)
        if direction == "net_import":
            # Less EV import can only move the total toward zero on the P axis, so
            # no confirmation run is needed; capped below the current draw.
            ceiling = max(0.0, current + safe_uncredited_headroom_a)
            if write_margin_a > 0.0 and ceiling >= min_current_a:
                # The next write is allowed only after the interval: lowered this much further, to the minimum at
                # most, so a house step in it fits (a ceiling under the minimum pauses as without the margin).
                ceiling = max(min_current_a, ceiling - write_margin_a)
            proposed = round_down_to_step(min(requested_current_a, ceiling), floor=min_current_a)
            return _legalize_or_pause(
                proposed, min_current_a, "reducing_current_due_to_active_import_overload"
            )
        if direction == "net_export":
            # Export overload: reducing import would worsen it and an increase is
            # not trusted during an overload. No reliable action, never "keep".
            return None, "active_export_overload_no_reliable_action"
        # Near zero or unclear: same refusal to guess.
        return None, "active_overload_direction_unclear_no_reliable_action"

    if abs(requested_current_a - current) < 1e-9:
        return current, "no_change_requested"

    if requested_current_a > current and held_still:
        # A still value is trusted for holding and lowering, never for raising: kept until the phase's power changes.
        return current, "held_still_no_raise"

    if requested_current_a > current:
        cap = increase_cap_a(
            current,
            safe_uncredited_headroom_a,
            signed_increase_headroom_a=signed_increase_headroom_a,
            increase_reserved_a=increase_reserved_a,
        )
        if write_margin_a > 0.0 and cap >= min_current_a:
            # A rate-limited charger's write keeps room free for a house step until its next write; never so much
            # that the margin alone pauses (or keeps from starting) a charge the fuse allows, nor below its draw.
            # Nor below its setting where the fuse alone allows that: a car draws some half an ampere under what it
            # is set to, and its draw rounded down lowered it an ampere at every write (the night of 2026-12-18:
            # 15, 14, 13, ... 7 A with the site at 15 A of 20).
            kept = current if assigned_current_a is None else max(current, min(cap, assigned_current_a))
            cap = max(min_current_a, kept, cap - write_margin_a)
        proposed = round_down_to_step(min(requested_current_a, cap), floor=min_current_a)
        return _legalize_or_pause(proposed, min_current_a, "increase_within_safe_uncredited_margin")

    # Decrease, not overloaded: the risky direction.
    direction = classify_direction(signed_active_power_w, zero_margin_w)
    if direction == "near_zero":
        return current, "near_zero_crossing_kept_unchanged"
    if direction == "net_export":
        # Net export: any reduction increases the export magnitude.
        return current, "decrease_would_increase_net_current_kept_unchanged"

    # direction == "net_import" from here on.
    if voltage_v is None or voltage_v <= 0:
        return current, "insufficient_consecutive_confirmation_kept_unchanged"
    # Assumes near-unity power factor for the EV load.
    delta_w = voltage_v * (current - requested_current_a)
    if delta_w > 2.0 * signed_active_power_w:
        # Beyond the theoretical bound even before any margin.
        return current, "decrease_would_increase_net_current_kept_unchanged"
    if confirmed_dir != "net_import":
        return current, "insufficient_consecutive_confirmation_kept_unchanged"
    if delta_w > help_margin_factor * signed_active_power_w:
        return current, "decrease_margin_exceeded_kept_unchanged"
    if direction_from_current and current - requested_current_a > safe_uncredited_headroom_a:
        # A signed current is |I| with a sign: how much of it is active is not known, so the drop is
        # kept within what the phase could take even if it all added to |net| (|net - d| <= |net| + d).
        return current, "decrease_margin_exceeded_kept_unchanged"
    return _legalize_or_pause(requested_current_a, min_current_a, "decrease_confirmed_safe")


ApplyabilityFailureKind = Literal[
    "no_proposal",
    "no_basis",
    "phase_unusable",
    "phase_value_missing",
    "phase_age_unknown",
    "phase_stale",
    "direction_changed",
]


@dataclass(frozen=True, slots=True)
class ApplyabilityFailure:
    """Which check stopped a write; `phase` is `None` for decision-level checks."""

    kind: ApplyabilityFailureKind
    phase: PhaseName | None = None


def _reading_failure(
    phase: PhaseName,
    value: float | None,
    age_s: float | None,
    reason: PhaseUnusableReason | None,
    max_age_s: float,
) -> ApplyabilityFailure | None:
    """Why one phase's signed reading cannot be decided on, or `None` when it can."""
    if reason is not None:
        return ApplyabilityFailure("phase_unusable", phase)
    if value is None:
        return ApplyabilityFailure("phase_value_missing", phase)
    if age_s is None:
        return ApplyabilityFailure("phase_age_unknown", phase)
    if age_s > max_age_s:
        return ApplyabilityFailure("phase_stale", phase)
    return None


def applyability_failure(
    *,
    decision: RegulatorDecision,
    signed_active_power_w: Mapping[PhaseName, float | None],
    signed_active_power_age_s: Mapping[PhaseName, float | None],
    signed_active_power_reason: Mapping[PhaseName, PhaseUnusableReason | None],
    max_age_s: float,
    zero_margin_w: float = DEFAULT_ZERO_MARGIN_W,
) -> ApplyabilityFailure | None:
    """The first reason `decision` may not be written now, or `None` if it may."""
    if decision.proposed_current_a is None:
        return ApplyabilityFailure("no_proposal")
    if not decision.basis:
        return ApplyabilityFailure("no_basis")
    for phase, basis in decision.basis.items():
        value = signed_active_power_w.get(phase)
        failure = _reading_failure(
            phase, value, signed_active_power_age_s.get(phase), signed_active_power_reason.get(phase), max_age_s
        )
        if failure is not None:
            return failure
        if classify_direction(value, zero_margin_w) != basis.direction:
            return ApplyabilityFailure("direction_changed", phase)
    return None


def measurement_lost(
    *, site_result: SiteCapacityResult, phases: Sequence[PhaseName], max_age_s: float
) -> ApplyabilityFailure | None:
    """The first of `phases` on which the site's measurement is lost, and how, or `None` while every one is read.

    Judged on the site's own reading of the phase as the site's state judges it: no value (`phase_value_missing`),
    no known age (`phase_age_unknown`), or a value no longer taken as alive (`phase_stale`: older than `max_age_s`
    and not re-reported unchanged since). Where the phase's direction is known, its signed reading missing or
    invalid counts too (`phase_unusable`); a direct site's phase whose sign is not confirmed is only the
    direction unknown, not a lost measurement, and a value merely unchanged for long is not lost either.
    """
    derived = site_result.measurement_mode == "derived_phase_current"
    for phase in phases:
        if site_result.measured_phase_current_a.get(phase) is None:
            return ApplyabilityFailure("phase_value_missing", phase)
        age_s = site_result.phase_age_s.get(phase)
        liveness = site_result.phase_liveness.get(phase)
        if age_s is None or liveness is None:
            return ApplyabilityFailure("phase_age_unknown", phase)
        if liveness not in ("fresh", "confirmed_unchanged"):
            return ApplyabilityFailure("phase_stale", phase)
        direction_known = derived or site_result.phase_direction_source.get(phase) is not None
        if direction_known and site_result.phase_signed_active_power_reason.get(phase) in ("missing", "invalid"):
            return ApplyabilityFailure("phase_unusable", phase)
    return None


def decision_still_applyable(
    *,
    decision: RegulatorDecision,
    signed_active_power_w: Mapping[PhaseName, float | None],
    signed_active_power_age_s: Mapping[PhaseName, float | None],
    signed_active_power_reason: Mapping[PhaseName, PhaseUnusableReason | None],
    max_age_s: float,
    zero_margin_w: float = DEFAULT_ZERO_MARGIN_W,
) -> bool:
    """Whether `decision` may still be written to a charger now.

    The site can swing between decision and write, so every phase in
    `decision.basis` must still be fresh, usable and classified in the same
    direction. A `None` proposal or empty `basis` is never applyable. Pure: the
    caller passes re-read measurements.
    """
    return (
        applyability_failure(
            decision=decision,
            signed_active_power_w=signed_active_power_w,
            signed_active_power_age_s=signed_active_power_age_s,
            signed_active_power_reason=signed_active_power_reason,
            max_age_s=max_age_s,
            zero_margin_w=zero_margin_w,
        )
        is None
    )


def _reduction_overloads_another_phase(
    *,
    site_result: SiteCapacityResult,
    request: ChargerRequest,
    phases: Sequence[PhaseName],
    proposed: float,
    voltage_by_phase: Mapping[PhaseName, float | None],
) -> bool:
    """Whether lowering the charger to `proposed` would push a phase that nets to export over the
    ceiling. Per phase, with `Ip` the signed active current and `Iq` the rest of the measured
    magnitude, the new current is `sqrt((Ip - drop)^2 + Iq^2)`. Unknown inputs count as overload."""
    measured_source = request.measured_current_a
    if measured_source is None:
        return True
    for phase in phases:
        measured = measured_source.get(phase).value
        drop = max(0.0, (measured or 0.0) - proposed)
        if drop <= 0.0:
            continue
        power = site_result.phase_signed_active_power_w.get(phase)
        magnitude = site_result.measured_phase_current_a.get(phase)
        margin = site_result.measured_margin_a.get(phase)
        voltage = voltage_by_phase.get(phase)
        if power is None or magnitude is None or margin is None or voltage is None or voltage <= 0:
            return True
        ceiling = magnitude + margin
        active = max(-magnitude, min(magnitude, power / voltage))
        if active >= 0.0:
            continue  # a net import only falls when the charger is lowered
        reactive_sq = max(0.0, magnitude * magnitude - active * active)
        if (active - drop) ** 2 + reactive_sq > ceiling * ceiling + 1e-9:
            return True
    return False


def decide_charging_current(
    *,
    site_result: SiteCapacityResult,
    request: ChargerRequest,
    voltage_by_phase: Mapping[PhaseName, float | None],
    confirmed_direction_by_phase: Mapping[PhaseName, DirectionClass | None],
    max_age_s: float,
    zero_margin_w: float = DEFAULT_ZERO_MARGIN_W,
    help_margin_factor: float = DEFAULT_HELP_MARGIN_FACTOR,
    headroom_by_phase: Mapping[PhaseName, float | None] | None = None,
    signed_headroom_by_phase: Mapping[PhaseName, float | None] | None = None,
    increase_reserved_by_phase: Mapping[PhaseName, float] | None = None,
) -> RegulatorDecision:
    """One charger's decision, combining every phase it draws from.

    Only where the direction is known on every phase the charger may draw on
    (`_direction_unknown_phase`). The most restrictive phase wins: an increase takes the
    smallest per-phase value, a decrease the largest (a charger cannot reduce
    one phase alone). Both pick an existing, already legal per-phase value.
    """
    direction_sources = site_result.phase_direction_source
    if site_result.measurement_mode == "derived_phase_current":
        # Derived mode always knows the direction from active power (its readings are checked per phase).
        direction_sources = {phase: "active_power" for phase in PHASES}
    if not any(direction_sources.get(phase) for phase in PHASES):
        return RegulatorDecision(None, "phase_direction_unknown", None, {})
    if request.requested_current_a is None:
        return RegulatorDecision(None, "requested_current_unknown", None, {})
    unknown_phase = _direction_unknown_phase(request, direction_sources)
    if unknown_phase is not None:
        return RegulatorDecision(None, "phase_direction_unknown", unknown_phase, {})
    phases = request.phases_used()
    if phases is None:
        return RegulatorDecision(None, "charger_phase_wiring_unknown", None, {})
    if request.measured_current_a is None:
        return RegulatorDecision(None, "charger_measurement_unusable", None, {})
    if request.switch_only:
        return decide_switched_load(
            site_result=site_result,
            request=request,
            phases=phases,
            voltage_by_phase=voltage_by_phase,
            confirmed_direction_by_phase=confirmed_direction_by_phase,
            max_age_s=max_age_s,
            zero_margin_w=zero_margin_w,
            headroom_by_phase=headroom_by_phase,
        )

    per_phase: dict[PhaseName, tuple[float | None, RegulatorReason]] = {}
    overloaded_phases: set[PhaseName] = set()
    basis: dict[PhaseName, PhaseDecisionBasis] = {}
    # Each phase's room for the charger on an increase (`increase_cap_a`), `None` where its decision is no increase.
    rooms: list[float | None] = []
    for phase in phases:
        measured = request.measured_current_a.get(phase)
        signed_w = site_result.phase_signed_active_power_w.get(phase)
        signed_age = site_result.phase_signed_active_power_age_s.get(phase)
        signed_reason = site_result.phase_signed_active_power_reason.get(phase)
        # Site-wide margin by default, or the remaining headroom passed in by
        # `allocate_regulator_decisions`.
        headroom = (
            headroom_by_phase.get(phase)
            if headroom_by_phase is not None
            else site_result.measured_margin_a.get(phase)
        )
        signed_headroom = (
            signed_headroom_by_phase.get(phase)
            if signed_headroom_by_phase is not None
            else site_result.phase_signed_margin_a.get(phase)
        )
        voltage = voltage_by_phase.get(phase)
        confirmed = confirmed_direction_by_phase.get(phase)

        value, reason = _decide_phase(
            safe_uncredited_headroom_a=headroom,
            signed_increase_headroom_a=signed_headroom,
            signed_active_power_w=signed_w,
            signed_active_power_age_s=signed_age,
            signed_active_power_reason=signed_reason,
            voltage_v=voltage,
            requested_current_a=request.requested_current_a,
            measured_current=measured,
            confirmed_dir=confirmed,
            max_age_s=max_age_s,
            zero_margin_w=zero_margin_w,
            help_margin_factor=help_margin_factor,
            min_current_a=request.min_current_a,
            direction_from_current=direction_sources.get(phase) == "signed_current",
            increase_reserved_a=(increase_reserved_by_phase or {}).get(phase, 0.0),
            held_still=site_result.phase_signed_active_power_held_still.get(phase) is not None,
            write_margin_a=request.write_margin_a,
            assigned_current_a=request.assigned_current_a,
        )
        per_phase[phase] = (value, reason)
        if reason == "increase_within_safe_uncredited_margin" and headroom is not None and measured.value is not None:
            room = increase_cap_a(
                measured.value,
                headroom,
                signed_increase_headroom_a=signed_headroom,
                increase_reserved_a=(increase_reserved_by_phase or {}).get(phase, 0.0),
            )
            rooms.append(room)
        else:
            rooms.append(None)
        if headroom is not None and headroom < 0.0:
            overloaded_phases.add(phase)
        basis[phase] = PhaseDecisionBasis(
            signed_active_power_w=signed_w,
            signed_active_power_age_s=signed_age,
            measured_current_a=measured.value,
            measured_current_age_s=measured.age_s,
            requested_current_a=request.requested_current_a,
            direction=classify_direction(signed_w, zero_margin_w),
            confirmed_direction=confirmed,
        )

    for phase in phases:
        value, reason = per_phase[phase]
        if value is None:
            if reason == "charger_measurement_unusable":
                # Its own reading cannot be used: lowered to its minimum while the site shows an overload.
                unread = unread_lowering(
                    site_result=site_result,
                    request=request,
                    phases=phases,
                    max_age_s=max_age_s,
                    zero_margin_w=zero_margin_w,
                )
                if unread is not None:
                    return unread
            return RegulatorDecision(None, reason, phase, basis)

    if overloaded_phases:
        # The fuse is in danger on at least one phase: the most restrictive phase wins, whatever
        # the others say (a hold or no-change on a healthy phase must not hide the overload).
        limiting_phase, (proposed, reason) = min(per_phase.items(), key=lambda kv: kv[1][0])
        if _reduction_overloads_another_phase(
            site_result=site_result,
            request=request,
            phases=phases,
            proposed=proposed,
            voltage_by_phase=voltage_by_phase,
        ):
            return RegulatorDecision(None, "active_overload_direction_unclear_no_reliable_action", limiting_phase, basis)
        return RegulatorDecision(
            proposed,
            reason,
            limiting_phase,
            basis,
            overload=proposed is not None,
            overloaded_phases=frozenset(overloaded_phases),
        )

    # Known only where every phase the charger draws on is an increase within its room: the tightest of them.
    fuse_room = None if not rooms or any(room is None for room in rooms) else min(r for r in rooms if r is not None)
    first_measured = request.measured_current_a.get(phases[0]).value or 0.0
    is_increase = request.requested_current_a > first_measured

    if is_increase:
        limiting_phase, (proposed, reason) = min(per_phase.items(), key=lambda kv: kv[1][0])
    else:
        limiting_phase, (proposed, reason) = max(per_phase.items(), key=lambda kv: kv[1][0])

    return RegulatorDecision(proposed, reason, limiting_phase, basis, fuse_room_a=fuse_room)


def decide_switched_load(
    *,
    site_result: SiteCapacityResult,
    request: ChargerRequest,
    phases: Sequence[PhaseName],
    voltage_by_phase: Mapping[PhaseName, float | None],
    confirmed_direction_by_phase: Mapping[PhaseName, DirectionClass | None],
    max_age_s: float,
    zero_margin_w: float = DEFAULT_ZERO_MARGIN_W,
    headroom_by_phase: Mapping[PhaseName, float | None] | None = None,
) -> RegulatorDecision:
    """The decision for a charger that can only be switched on and off (`ChargerRequest.switch_only`).

    It cannot be lowered, only paused whole, so there is one action: while it draws on a phase that is over the
    limit (its headroom negative) on a net import, it is paused (`0.0`, an import overload like any must-lower).
    On an export or unclear overload nothing is reliable (`None`), as for any charger. Otherwise its draw is kept
    as it is (`no_change_requested`): a drawing charger is never paused on a merely tight margin, and one not
    drawing yet is offered its switched current where every phase has room for it (else `0.0` with
    `paused_safe_current_below_charger_minimum`, which pauses nothing: only an overload does). Taken after the
    chargers whose current can be set while the site is over (`allocate_regulator_decisions`), so they are lowered
    first, in their own order, and this one pauses only for what is still over.
    """
    measured_source = request.measured_current_a
    if measured_source is None:
        return RegulatorDecision(None, "charger_measurement_unusable", None, {})
    basis: dict[PhaseName, PhaseDecisionBasis] = {}
    headrooms: dict[PhaseName, float] = {}
    draws = 0.0
    for phase in phases:
        measured = measured_source.get(phase)
        if (
            measured.value is None
            or measured.problem is not None
            or measured.age_s is None
            or measured.age_s > max_age_s
        ):
            # Its own reading cannot be used: paused whole while the site shows an overload, unless known to be idle.
            unread = unread_lowering(
                site_result=site_result,
                request=request,
                phases=phases,
                max_age_s=max_age_s,
                zero_margin_w=zero_margin_w,
            )
            return unread or RegulatorDecision(None, "charger_measurement_unusable", phase, basis)
        signed_w = site_result.phase_signed_active_power_w.get(phase)
        signed_age = site_result.phase_signed_active_power_age_s.get(phase)
        if (
            signed_w is None
            or site_result.phase_signed_active_power_reason.get(phase) is not None
            or signed_age is None
            or signed_age > max_age_s
        ):
            return RegulatorDecision(None, "phase_measurement_unusable", phase, basis)
        headroom = (
            headroom_by_phase.get(phase) if headroom_by_phase is not None else site_result.measured_margin_a.get(phase)
        )
        if headroom is None:
            return RegulatorDecision(None, "phase_measurement_unusable", phase, basis)
        headrooms[phase] = headroom
        draws = max(draws, measured.value)
        basis[phase] = PhaseDecisionBasis(
            signed_active_power_w=signed_w,
            signed_active_power_age_s=signed_age,
            measured_current_a=measured.value,
            measured_current_age_s=measured.age_s,
            requested_current_a=request.requested_current_a,
            direction=classify_direction(signed_w, zero_margin_w),
            confirmed_direction=confirmed_direction_by_phase.get(phase),
        )
    overloaded = [phase for phase in phases if headrooms[phase] < 0.0]
    drawing = draws >= SWITCHED_DRAWING_FROM_A
    if overloaded:
        limiting_phase = min(overloaded, key=lambda phase: headrooms[phase])
        for phase in overloaded:
            direction = basis[phase].direction
            if direction == "net_export":
                return RegulatorDecision(None, "active_export_overload_no_reliable_action", phase, basis)
            if direction != "net_import":
                return RegulatorDecision(None, "active_overload_direction_unclear_no_reliable_action", phase, basis)
        if not drawing:
            return RegulatorDecision(draws, "no_change_requested", limiting_phase, basis)
        if _reduction_overloads_another_phase(
            site_result=site_result,
            request=request,
            phases=phases,
            proposed=0.0,
            voltage_by_phase=voltage_by_phase,
        ):
            return RegulatorDecision(None, "active_overload_direction_unclear_no_reliable_action", limiting_phase, basis)
        return RegulatorDecision(
            0.0,
            "switched_load_paused_for_import_overload",
            limiting_phase,
            basis,
            overload=True,
            overloaded_phases=frozenset(overloaded),
        )
    if drawing or not request.requested_current_a:
        return RegulatorDecision(draws, "no_change_requested", None, basis)
    # On, and not drawing yet: its whole switched current where every phase has room for it.
    needed = request.requested_current_a
    limiting_phase = min(phases, key=lambda phase: headrooms[phase] + basis[phase].measured_current_a)  # type: ignore[operator]
    if all(headrooms[phase] + (basis[phase].measured_current_a or 0.0) >= needed for phase in phases):
        return RegulatorDecision(needed, "increase_within_safe_uncredited_margin", limiting_phase, basis)
    return RegulatorDecision(0.0, "paused_safe_current_below_charger_minimum", limiting_phase, basis)


def magnitude_overload_lowering(
    *,
    site_result: SiteCapacityResult,
    request: ChargerRequest,
    max_age_s: float,
    held_reason: RegulatorReason = "phase_direction_unknown",
) -> RegulatorDecision:
    """For a charger in a charge on a phase whose direction is not known: lowered only where a phase it draws on,
    not one known now to export, is over the limit by |I| (`measured_margin_a` < 0), to its own current plus
    that margin on the tightest such phase (what the sun's capped write allowed before), a pause (0, same reason)
    where that is below its minimum or the charger can only be switched; otherwise held (`held_reason`, `None`:
    `magnitude_decision` then judges a raise). The sign of the overload is not known, so this guards the fuse as a
    magnitude-only site always did; it is no better than that."""
    held = RegulatorDecision(None, held_reason, None, {})
    if site_result.measurement_mode == "derived_phase_current":
        return held  # a derived site knows the direction on every phase
    # Every phase but one known now to export: a phase over the limit by export is never lowered on (the car's draw
    # reduces it), while one known to import is lowered as an import overload is.
    known = site_result.phase_direction_source
    signed_power = site_result.phase_signed_active_power_w
    phases = request.phases_used()
    measured_source = request.measured_current_a
    if phases is None or measured_source is None:
        return held
    if any(reading_unusable(measured_source.get(phase), max_age_s) for phase in phases):
        # Its own reading cannot be used: to its minimum (a switch-only charger paused) while a phase is over by |I|.
        unread = unread_lowering(
            site_result=site_result, request=request, phases=phases, max_age_s=max_age_s, direction_known=False
        )
        return unread or held
    ceilings: dict[PhaseName, float] = {}
    basis: dict[PhaseName, PhaseDecisionBasis] = {}
    for phase in phases:
        measured = measured_source.get(phase)
        margin = site_result.measured_margin_a.get(phase)
        if (
            measured.value is None
            or measured.problem is not None
            or measured.age_s is None
            or measured.age_s > max_age_s
            or margin is None
        ):
            return held
        basis[phase] = PhaseDecisionBasis(
            signed_active_power_w=None,
            signed_active_power_age_s=None,
            measured_current_a=measured.value,
            measured_current_age_s=measured.age_s,
            requested_current_a=request.requested_current_a,
            direction=None,
            confirmed_direction=None,
        )
        exporting = bool(known.get(phase)) and (signed_power.get(phase) or 0.0) < 0.0
        if margin < 0.0 and not exporting:
            ceiling = max(0.0, measured.value + margin)
            if request.write_margin_a > 0.0 and not request.switch_only and ceiling >= request.min_current_a:
                # The rate-limited charger's next write comes only after its interval: further, to its minimum at most.
                ceiling = max(request.min_current_a, ceiling - request.write_margin_a)
            ceilings[phase] = ceiling
    if not ceilings:
        return held
    limiting_phase = min(ceilings, key=lambda phase: ceilings[phase])
    proposed = round_down_to_step(ceilings[limiting_phase], floor=None if request.switch_only else request.min_current_a)
    if request.switch_only or 0.0 < proposed < request.min_current_a:
        # A pause, but kept under this reason: only its own apply path writes it (it needs no signed power). A
        # charger that can only be switched cannot be lowered: any lowering the overload calls for is its pause.
        proposed = 0.0
    return RegulatorDecision(
        proposed, MAGNITUDE_LOWERING_REASON, limiting_phase, basis, overloaded_phases=frozenset(ceilings)
    )


def magnitude_decision(
    *,
    site_result: SiteCapacityResult,
    request: ChargerRequest,
    max_age_s: float,
    headroom_by_phase: Mapping[PhaseName, float | None] | None = None,
    increase_reserved_by_phase: Mapping[PhaseName, float] | None = None,
    held_reason: RegulatorReason = "phase_direction_unknown",
) -> RegulatorDecision:
    """The decision for a charger in a charge on a phase whose direction is not known, on the measured magnitude
    alone: the overload lowering first (`magnitude_overload_lowering`, on the site's own margins: every charger over
    is lowered); else, with the charger drawing below its request, a raise within the room |I| leaves on every
    phase it draws on (`increase_within_room_on_current_magnitude_direction_unknown`): on each phase the charger's
    own current plus the phase's room (`headroom_by_phase`, the site's `measured_margin_a` by default, less
    `increase_reserved_by_phase`, room another writer was given and has not drawn yet), the tightest phase winning,
    rounded down to a whole amp and never above the request. Whichever way a phase flows, a raise of d on it gives at
    most |I| + d, so a step within `limit - |I|` cannot overload the fuse; export is not counted as room. Held
    (`held_reason`, `None`) where nothing is to be done: no room for a whole amp, a request not above what the
    charger draws, a lowering that is not an overload (that needs the direction: another writer's, or nobody's), a
    charger not drawing yet (a start gives it its current; a paused charge is resumed, not raised), one that can only
    be switched, or an unusable reading."""
    lowering = magnitude_overload_lowering(
        site_result=site_result, request=request, max_age_s=max_age_s, held_reason=held_reason
    )
    if lowering.proposed_current_a is not None or site_result.measurement_mode == "derived_phase_current":
        return lowering
    phases = request.phases_used()
    measured_source = request.measured_current_a
    requested = request.requested_current_a
    if phases is None or measured_source is None or requested is None or request.switch_only:
        return lowering
    basis: dict[PhaseName, PhaseDecisionBasis] = {}
    caps: dict[PhaseName, float] = {}
    for phase in phases:
        measured = measured_source.get(phase)
        room = (
            headroom_by_phase.get(phase) if headroom_by_phase is not None else site_result.measured_margin_a.get(phase)
        )
        if (
            measured.value is None
            or measured.problem is not None
            or measured.age_s is None
            or measured.age_s > max_age_s
            or room is None
        ):
            return lowering
        basis[phase] = PhaseDecisionBasis(
            signed_active_power_w=None,
            signed_active_power_age_s=None,
            measured_current_a=measured.value,
            measured_current_age_s=measured.age_s,
            requested_current_a=requested,
            direction=None,
            confirmed_direction=None,
        )
        # Less the room a rate-limited charger's write keeps free (`rate_limit_margin_a`); a raise only, so the
        # margin never lowers the charger here.
        room = max(0.0, room - (increase_reserved_by_phase or {}).get(phase, 0.0) - request.write_margin_a)
        caps[phase] = measured.value + room
    drawn = max(basis[phase].measured_current_a or 0.0 for phase in phases)
    if drawn < SWITCHED_DRAWING_FROM_A or requested <= drawn:
        return lowering
    limiting_phase = min(caps, key=lambda phase: caps[phase])
    proposed = round_down_to_step(min(requested, caps[limiting_phase]), floor=request.min_current_a)
    if proposed <= drawn or proposed < request.min_current_a:
        return lowering
    return RegulatorDecision(proposed, MAGNITUDE_RAISE_REASON, limiting_phase, basis)


def direction_phases(request: ChargerRequest) -> tuple[PhaseName, ...]:
    """Every phase a charger may draw on: a single-phase charger's chosen phase or the one its own
    current shows it on, else all three (a three-phase charger, or an "Automatic" one only reckoned on
    the worst phase, which may be drawing on any)."""
    if request.phases == 1 and request.phase_basis in ("chosen", "measured") and request.phase is not None:
        return (request.phase,)
    return PHASES


def _direction_unknown_phase(
    request: ChargerRequest, direction_sources: Mapping[PhaseName, object]
) -> PhaseName | None:
    """The first phase in `direction_phases` without a known direction, or `None`."""
    for phase in direction_phases(request):
        if not direction_sources.get(phase):
            return phase
    return None


def _raises_on_credit(
    decision: RegulatorDecision,
    request: ChargerRequest,
    own: DirectPhaseMeasurement | None,
    phases: Sequence[PhaseName],
    tolerance_a: float,
) -> bool:
    """Whether `decision` goes above the credited draw on a phase where the request's reading is a credit (more
    than the charger's own reading `own`) by more than `tolerance_a`."""
    proposed = decision.proposed_current_a
    credited = request.measured_current_a
    if proposed is None or credited is None:
        return False
    for phase in phases:
        value = credited.get(phase).value
        own_value = None if own is None else own.get(phase).value
        if value is None or (own_value is not None and value <= own_value):
            continue
        if proposed > value + tolerance_a:
            return True
    return False


def allocate_regulator_decisions(
    *,
    site_result: SiteCapacityResult,
    requests: Sequence[ChargerRequest],
    voltage_by_phase: Mapping[PhaseName, float | None],
    confirmed_direction_by_phase: Mapping[PhaseName, DirectionClass | None],
    max_age_s: float,
    zero_margin_w: float = DEFAULT_ZERO_MARGIN_W,
    help_margin_factor: float = DEFAULT_HELP_MARGIN_FACTOR,
    own_measured_current_a: Mapping[str, DirectPhaseMeasurement | None] | None = None,
    credit_raise_tolerance_a: float = 1.0,
    increase_reserved_by_phase: Mapping[PhaseName, float] | None = None,
    direction_unknown_in_charge: Collection[str] = (),
    direction_unknown_at_start: Collection[str] = (),
) -> dict[str, RegulatorDecision]:
    """One decision per charger, computed sequentially so chargers sharing a phase
    are never offered the same headroom.

    `direction_unknown_in_charge` names the chargers in a charge: one of them `decide_charging_current` cannot
    decide for want of a direction (`phase_direction_unknown`) is decided on the measured magnitude instead
    (`magnitude_decision`), on the same shared headroom. `direction_unknown_at_start` names those whose charge
    started without a direction: they are decided on the magnitude alone whatever is known now, held under
    `phase_direction_unknown_at_charge_start` (the writer settled at the start keeps the charge, `SiteCapacityController`).
    A magnitude decision that holds blocks no phase: the charger keeps what it draws, which the site reading carries.

    Chargers are processed in `allocation_order` (priority, then the site's charger order), or while a phase is over
    the limit in `overload_order` (lowest priority first, so the cut is taken from "last" first). A per-phase
    `remaining`
    headroom starts at `site_result.measured_margin_a` and shrinks by
    `proposed - measured` after each decision. A `None` decision blocks its
    phases for the rest of the cycle; later chargers sharing one are refused.

    `own_measured_current_a` is each charger's own reading where its request carries a credited one (a start the
    site meter shows before the charger does). A credited reading may keep a charger from a pause or a lowering,
    never raise it: a decision that goes more than `credit_raise_tolerance_a` above the credited draw on a credited
    phase rests on the credit for an increase, and the decision on the charger's own reading is taken instead.

    While a phase is over the limit and a switch-only charger takes part, the overload is resolved in one pass by
    priority class, lowest first ("last", then "normal", then "first"), and within each class (`_allocate_staged`):
    the chargers whose current can be set are lowered, at most to their minimum; if still over, the switch-only
    chargers are paused whole; only then are the chargers whose current can be set paused. A charger held at its
    minimum on that account is marked `pause_if_switched_pause_fails`.
    """
    allocator = _Allocator(
        site_result=site_result,
        voltage_by_phase=voltage_by_phase,
        confirmed_direction_by_phase=confirmed_direction_by_phase,
        max_age_s=max_age_s,
        zero_margin_w=zero_margin_w,
        help_margin_factor=help_margin_factor,
        own_measured_current_a=own_measured_current_a,
        credit_raise_tolerance_a=credit_raise_tolerance_a,
        increase_reserved_by_phase=increase_reserved_by_phase,
        direction_unknown_in_charge=direction_unknown_in_charge,
        direction_unknown_at_start=direction_unknown_at_start,
    )
    overloaded = any(margin is not None and margin < 0.0 for margin in site_result.measured_margin_a.values())
    if overloaded and any(request.switch_only for request in requests):
        return allocator.staged(requests)
    for request in overload_order(requests) if overloaded else allocation_order(requests):
        allocator.decide(request)
    return allocator.decisions


def _priority_rank(request: ChargerRequest) -> int:
    return charger_order_key(request.priority, request.order, request.charger_entry_id)[0]


def overload_order(requests: Sequence[ChargerRequest]) -> list[ChargerRequest]:
    """The order an import overload is cut in: lowest priority first (the bottom of the site's priority list up; before
    one is stored "last", then "normal", then "first", each class in the site's own order, `allocation_order`). The charger decided first is given the negative headroom,
    so it takes the cut: a charger set to First keeps what it asks for as long as the others can give way."""
    ordered = allocation_order(requests)
    return sorted(ordered, key=lambda request: -_priority_rank(request))


class _Allocator:
    """The shared headroom of one allocation pass (`allocate_regulator_decisions`)."""

    def __init__(
        self,
        *,
        site_result: SiteCapacityResult,
        voltage_by_phase: Mapping[PhaseName, float | None],
        confirmed_direction_by_phase: Mapping[PhaseName, DirectionClass | None],
        max_age_s: float,
        zero_margin_w: float,
        help_margin_factor: float,
        own_measured_current_a: Mapping[str, DirectPhaseMeasurement | None] | None,
        credit_raise_tolerance_a: float,
        increase_reserved_by_phase: Mapping[PhaseName, float] | None,
        direction_unknown_in_charge: Collection[str] = (),
        direction_unknown_at_start: Collection[str] = (),
    ) -> None:
        self.site_result = site_result
        self.voltage_by_phase = voltage_by_phase
        self.confirmed_direction_by_phase = confirmed_direction_by_phase
        self.max_age_s = max_age_s
        self.zero_margin_w = zero_margin_w
        self.help_margin_factor = help_margin_factor
        self.own_measured_current_a = own_measured_current_a
        self.credit_raise_tolerance_a = credit_raise_tolerance_a
        self.increase_reserved_by_phase = increase_reserved_by_phase
        self.direction_unknown_in_charge = frozenset(direction_unknown_in_charge)
        self.direction_unknown_at_start = frozenset(direction_unknown_at_start)
        self.remaining: dict[PhaseName, float | None] = dict(site_result.measured_margin_a)
        self.remaining_signed: dict[PhaseName, float | None] = dict(site_result.phase_signed_margin_a)
        self.blocked_phases: set[PhaseName] = set()
        # Phases a switch-only charger with no reliable decision draws on, in a staged pass: nothing may be raised
        # there, but a lowering still goes ahead (an undetermined switch-only charger never holds back the fuse).
        self.no_raise_phases: set[PhaseName] = set()
        self.decisions: dict[str, RegulatorDecision] = {}
        # The request each decision was taken on (its own reading where a credit was set aside).
        self.used: dict[str, ChargerRequest] = {}
        # In a staged overload pass (`staged`).
        self._staging = False

    def _on_magnitude(self, request: ChargerRequest) -> bool:
        """Whether this charger is decided on the measured magnitude where its direction is not known (a charge)."""
        return request.charger_entry_id in self.direction_unknown_in_charge or (
            request.charger_entry_id in self.direction_unknown_at_start
        )

    def _decide_request(self, request: ChargerRequest) -> RegulatorDecision:
        """One charger's decision on the headroom left: the full rules, or the magnitude's where the direction is
        not known and the charger is in a charge (`allocate_regulator_decisions`)."""
        if request.charger_entry_id in self.direction_unknown_at_start:
            return magnitude_decision(
                site_result=self.site_result,
                request=request,
                max_age_s=self.max_age_s,
                headroom_by_phase=self.remaining,
                increase_reserved_by_phase=self.increase_reserved_by_phase,
                held_reason="phase_direction_unknown_at_charge_start",
            )
        decision = decide_charging_current(
            site_result=self.site_result,
            request=request,
            voltage_by_phase=self.voltage_by_phase,
            confirmed_direction_by_phase=self.confirmed_direction_by_phase,
            max_age_s=self.max_age_s,
            zero_margin_w=self.zero_margin_w,
            help_margin_factor=self.help_margin_factor,
            headroom_by_phase=self.remaining,
            signed_headroom_by_phase=self.remaining_signed,
            increase_reserved_by_phase=self.increase_reserved_by_phase,
        )
        if decision.reason == "phase_direction_unknown" and request.charger_entry_id in self.direction_unknown_in_charge:
            return magnitude_decision(
                site_result=self.site_result,
                request=request,
                max_age_s=self.max_age_s,
                headroom_by_phase=self.remaining,
                increase_reserved_by_phase=self.increase_reserved_by_phase,
            )
        return decision

    def _decide_one(self, request: ChargerRequest) -> tuple[ChargerRequest, RegulatorDecision]:
        decision = self._decide_request(request)
        phases_used = request.phases_used()
        own = (self.own_measured_current_a or {}).get(request.charger_entry_id, request.measured_current_a)
        if (
            own is not request.measured_current_a
            and phases_used is not None
            and _raises_on_credit(decision, request, own, phases_used, self.credit_raise_tolerance_a)
        ):
            request = replace(request, measured_current_a=own)
            decision = self._decide_request(request)
        return request, decision

    def decide(self, request: ChargerRequest, *, floor_at_minimum: bool = False) -> RegulatorDecision:
        """Decide `request` on the headroom left and take its share; `floor_at_minimum` holds an overload's pause
        of a charger whose current can be set at its minimum instead (a staged pass, `staged`)."""
        phases_used = request.phases_used()
        if phases_used is not None and self.blocked_phases.intersection(phases_used):
            decision = RegulatorDecision(
                None, "shared_phase_blocked_by_another_chargers_undetermined_decision", None, {}
            )
            self.decisions[request.charger_entry_id] = decision
            return decision
        request, decision = self._decide_one(request)
        # A decision made with the charger's own reading unusable is the overload's lowering to its minimum, or pause.
        unread = phases_used is not None and decision.proposed_current_a is not None and self._unread(request, phases_used)
        if (
            phases_used is not None
            and not unread
            and self.no_raise_phases.intersection(phases_used)
            and not _lowers(decision, request)
        ):
            decision = RegulatorDecision(
                None, "shared_phase_blocked_by_another_chargers_undetermined_decision", None, {}
            )
            self.decisions[request.charger_entry_id] = decision
            return decision
        if (
            floor_at_minimum
            and decision.overload
            and decision.proposed_current_a is not None
            and decision.proposed_current_a < request.min_current_a
        ):
            decision = replace(
                decision,
                proposed_current_a=float(request.min_current_a),
                reason="reducing_current_due_to_active_import_overload",
                pause_if_switched_pause_fails=True,
            )
        self.decisions[request.charger_entry_id] = decision
        self.used[request.charger_entry_id] = request
        if phases_used is None:
            return decision
        if unread:
            # Lowered (or paused) with its own reading unusable: what that frees is not known, so it is counted as
            # nothing, and nothing is raised on its phases meanwhile; the others' lowerings still go ahead.
            self.no_raise_phases.update(phases_used)
            return decision
        if decision.proposed_current_a is None:
            if decision.reason in DIRECTION_UNKNOWN_REASONS and self._on_magnitude(request):
                # Held on the magnitude: the charger keeps what it draws, which the site reading carries already.
                return decision
            if (request.switch_only and self._staging) or decision.reason == "charger_measurement_unusable":
                # A charger left alone because its own reading cannot be used (idle, off, or with no reliable
                # action) takes no raise on its phases, but never holds back another charger's lowering: in an
                # overload the readable ones are still cut.
                self.no_raise_phases.update(phases_used)
            else:
                self.blocked_phases.update(phases_used)
            return decision
        self._take(request, phases_used, decision.proposed_current_a, None)
        return decision

    def _unread(self, request: ChargerRequest, phases_used: Sequence[PhaseName]) -> bool:
        """Whether the charger's own reading cannot be used on a phase it draws on (`reading_unusable`)."""
        measured = request.measured_current_a
        return measured is not None and any(
            reading_unusable(measured.get(phase), self.max_age_s) for phase in phases_used
        )

    def _take(
        self, request: ChargerRequest, phases_used: Sequence[PhaseName], proposed: float, before: float | None
    ) -> None:
        """Shrink the headroom by what `request` is given beyond what it draws (or, with `before`, beyond what it
        was given before)."""
        measured_source = request.measured_current_a
        if measured_source is None:
            # Explicit `None` check rather than `assert`, so it holds under `python -O`.
            self.blocked_phases.update(phases_used)
            return
        for phase in phases_used:
            base = before if before is not None else measured_source.get(phase).value
            if self.remaining[phase] is not None and base is not None:
                self.remaining[phase] = self.remaining[phase] - (proposed - base)
                if self.remaining_signed[phase] is not None:
                    self.remaining_signed[phase] = self.remaining_signed[phase] - (proposed - base)

    def staged(self, requests: Sequence[ChargerRequest]) -> dict[str, RegulatorDecision]:
        """The staged overload pass (`allocate_regulator_decisions`)."""
        self._staging = True
        ordered = allocation_order(requests)
        ranks = sorted({_priority_rank(r) for r in ordered}, reverse=True)
        for rank in ranks:
            members = [r for r in ordered if _priority_rank(r) == rank]
            floored: list[str] = []
            for request in members:
                if not request.switch_only:
                    decision = self.decide(request, floor_at_minimum=True)
                    if decision.pause_if_switched_pause_fails:
                        floored.append(request.charger_entry_id)
            for request in members:
                if request.switch_only:
                    self.decide(request)
            for charger_entry_id in floored:
                request = self.used[charger_entry_id]
                decision = self.decisions[charger_entry_id]
                phases_used = request.phases_used() or ()
                if any(self.remaining[p] is not None and self.remaining[p] < 0.0 for p in phases_used):
                    # Still over with the switch-only chargers paused: this one is paused too.
                    self.decisions[charger_entry_id] = replace(
                        decision,
                        proposed_current_a=0.0,
                        reason="paused_safe_current_below_charger_minimum",
                        pause_if_switched_pause_fails=False,
                    )
                    self._take(request, phases_used, 0.0, decision.proposed_current_a)
        return self.decisions


def _lowers(decision: RegulatorDecision, request: ChargerRequest) -> bool:
    """Whether `decision` gives the charger less than it draws now on every phase it uses."""
    proposed = decision.proposed_current_a
    measured = request.measured_current_a
    phases = request.phases_used()
    if proposed is None or measured is None or not phases:
        return False
    values = [measured.get(phase).value for phase in phases]
    return all(value is not None and proposed < value for value in values)
