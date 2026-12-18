"""The reasons of the regulator's decisions the site controller acts on, where its pure decisions (`decide/`) can read
them without Home Assistant; `const.py` exports them as before."""

from __future__ import annotations

from ...regulator import MAGNITUDE_RAISE_REASON, UNREAD_LOWERING_REASON

#: The import target's two decisions (`site/regulator.py`): a lowering, never an overload's.
REASON_IMPORT_TARGET_HELD = "import_target_held"

REASON_IMPORT_TARGET_PAUSED = "import_target_paused"

IMPORT_TARGET_REASONS = frozenset({REASON_IMPORT_TARGET_HELD, REASON_IMPORT_TARGET_PAUSED})

#: The regulator kept a charger where it was rather than raise it on a phase whose active power sits still
#: (`regulator._decide_phase`'s `held_still`); no yield step, probe or resume raises it either.
REASON_HELD_STILL_NO_RAISE = "held_still_no_raise"

#: The regulator decision a charger whose own reading is too old to decide on gets (`site/regulator.py`). An OCPP
#: charger sends no meter values while no transaction runs, so a charger load balancing stopped reads its last value,
#: unchanged and unreported, for as long as it is stopped.
REASON_CHARGER_MEASUREMENT_UNUSABLE = "charger_measurement_unusable"

REASON_MAGNITUDE_LOWERING = "lowering_overload_on_current_magnitude_direction_unknown"

#: The regulator's lowering to its minimum of a charger whose own reading cannot be used, for an overload the site's
#: own measurement shows (`regulator.unread_lowering`): written on its own path (`_async_apply_unread_lowering`),
#: which reads nothing from the charger and stops the charge if the overload does not end with the minimum.
REASON_UNREAD_LOWERING = UNREAD_LOWERING_REASON

# The regulator's raise of a charge on a phase whose direction is not known, within the room the measured |I| leaves
# (`regulator.magnitude_decision`): written on its own path (`_async_apply_magnitude_raise`), which needs no signed
# power, with the step guard's margin and the damper's deadband and dwell as any raise.
REASON_MAGNITUDE_RAISE = MAGNITUDE_RAISE_REASON

# The regulator's reasons for deciding nothing on a charger because a phase's direction is not known: an overload by
# |I| still lowers it (`magnitude_overload_lowering`), a charge below its request is raised within the room |I| leaves
# (`magnitude_decision`), and a charge that lowering paused is still resumed.
DIRECTION_UNKNOWN_REASONS = frozenset({"phase_direction_unknown", "phase_direction_unknown_at_charge_start"})

#: The regulator's raise within the room the fuse leaves, its write margin kept (`regulator._decide_phase`).
REASON_INCREASE_WITHIN_MARGIN = "increase_within_safe_uncredited_margin"

#: The same decision told in the log and the decision record where it gives the charger less than it is set to: it is
#: an increase on what the charger draws (its own reading lags a start or a raise), a lowering on what it was given.
REASON_LOWERING_WITHIN_MARGIN = "lowering_within_safe_uncredited_margin"


def logged_reason(reason: str, proposed_a: float | None, from_a: float | None) -> str:
    """The reason a decision is told under: the regulator's own, but its raise within the room the fuse leaves
    (`REASON_INCREASE_WITHIN_MARGIN`) is a lowering (`REASON_LOWERING_WITHIN_MARGIN`) when it proposes less than the
    charger was set to (`from_a`). Every other reason is told as it is."""
    if reason == REASON_INCREASE_WITHIN_MARGIN and proposed_a is not None and from_a is not None and proposed_a < from_a:
        return REASON_LOWERING_WITHIN_MARGIN
    return reason


#: Why a release ended (`_release_end`, in the change log).
RELEASE_END_DEPARTURE_PASSED = "departure_passed"

RELEASE_END_UNPLUGGED = "unplugged"

RELEASE_END_CHARGE_ENDED = "charge_ended"

RELEASE_END_NOON = "noon"

RELEASE_END_DEPARTURE_CHANGED = "departure_changed"

RELEASE_END_TARGET_REMOVED = "target_removed"
