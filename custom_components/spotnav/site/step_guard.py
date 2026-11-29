"""Steps toward the fuse without bouncing on it: the regulator's proposal against what was written last.

The regulator (`site/regulator.py`) proposes `charger reading + headroom` on every reading. Two
things make that bounce when it is written as it stands (the night of 2026-10-17: a car stepped
7 -> 14 A, was cut 14 -> 9 -> 7 A five seconds later, and the same again every minute):

* A charger reports its own current far less often than the site meter reports the site (an OCPP
  charger about once a minute). Right after a step up the site already carries the new draw while
  the charger still reports the old one, so `reading + headroom` comes out at about the old value:
  a lowering on a site that is not over anything.
* A step aimed at the very edge of the headroom lands over it as often as not, and is then cut.

So, per charger, between the regulator and the damper:

1. A step up stops `UP_MARGIN_A` short of the edge the regulator offered (never below what is on
   the charger on that account), and never goes back to a level that overshot within
   `OVERSHOOT_BACKOFF_S` (it stays `UP_MARGIN_A` below it).
2. A lowering on a charger reading taken before the last write could show (the write is "in
   flight", within `IN_FLIGHT_S` of it) is held while no phase is over its limit, and while one is
   over by no more than `TRIM_MAX_OVER_A` it takes off only what the site is over plus
   `UP_MARGIN_A`, from what was written. A charger draws at most what it was set to, so that much
   off the setting takes the excess off the site.
3. A second lowering on the same site reading as the last one is held: one reading, one cut.
4. An overload of more than `TRIM_MAX_OVER_A` always goes through at the regulator's own value,
   at once: none of the above holds back a real overload.
5. One reading, one cut, for an overload too, with one proof asked (`cut_took_on_reading`): after a cut
   (a lowering or a pause) on a site reading, a cut again on that same reading is held while the
   charger's own reading, taken since the cut went out, shows the cut took (the charger draws at most
   what was written plus `UP_MARGIN_A`). A site reading taken while the charger drew its old current,
   reckoned against the charger's new one, is the house load counted too high by the whole cut (the
   night of 2026-11-11: 18 -> 9 A at 03:00:06 on a reading of 26.35 A, and on that same reading with
   the charger at 8.8 A a pause four seconds later). A charger still above what was written is cut
   again at once, and the next reading of the phase decides as it would have, cut or pause included. Nor while
   a phase over the limit has a reading newer than the one of it the cut was made on: the limiting phase's
   reading is not the only one an overload shows on, and a newer overload on another phase is cut at once.

What was written last is what the site was told, by the regulator and by every other path that writes
a current (a start, a resend after a status blip, the deferred session write, the sun's own write). As
a last line, an overload is also measured against the charger's own reading when that reading is fresh
and shows the charger a step above what was written (`charger_above_written`): a limit the charger
dropped by itself, or a write nobody told the site of, never reads as "no change".

The limit is the regulator's (`main fuse - the site's safety margin`, whatever that margin is,
0 included); the margins here are on the step, not on the fuse. Pure: times are passed in seconds.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

# How far (A) short of the offered headroom a step up stops; one amp is the smallest step a charger
# takes, so the car settles one step below the edge instead of on it.
UP_MARGIN_A = 1.0

# An overload (A over the limit) above this is real, not a step's overshoot: cut at once and fully.
TRIM_MAX_OVER_A = 2.0

# How long (s) after a write a charger reading older than the write is taken as not showing it yet.
IN_FLIGHT_S = 90.0

# How long (s) after a write the charger is given to reach it before its reading counts.
CATCH_UP_S = 10.0
#: How long after a lowering the site's own meter must still show the overload for the charger's older reading to count
#: (`charger_above_written`): a car at a steady current reports no new reading at all.
STILL_OVER_S = 30.0

# How long (s) a level that overshot is not tried again.
OVERSHOOT_BACKOFF_S = 600.0

# A charger reading taken within this (s) of a write is from before it: a charger writes its phases in the instant
# the site's write goes out as often as not, and a reading's time is reckoned back from an age the site calculated
# up to a second earlier (`CALCULATION_REUSE_S`), which makes the reading look later than it was. No car follows a
# write within two seconds.
CUT_SHOWN_AFTER_S = 2.0

GuardRule = Literal[
    "up_margin",
    "overshoot_backoff",
    "held_step_in_flight",
    "trimmed_overshoot",
    "held_same_reading",
]


@dataclass(frozen=True, slots=True)
class GuardResult:
    """The proposal to go on with, and the rule that changed it (`None`: unchanged)."""

    proposed_a: float
    rule: GuardRule | None = None


class StepGuard:
    """One charger's memory of its last step up, its last cut and the level that overshot."""

    def __init__(self) -> None:
        self._last_up_at: float | None = None
        self._last_write_at: float | None = None
        self._last_cut_reading_at: float | None = None
        # Each phase's reading the last cut was made on (when it was taken), where the cut's caller told it.
        self._cut_phase_read_at: dict[str, float | None] = {}
        self._overshot_a: float | None = None
        self._overshot_until: float | None = None

    @property
    def overshot_a(self) -> float | None:
        return self._overshot_a

    def _in_flight(self, now: float, charger_read_at: float | None) -> bool:
        """Whether the charger's reading was taken before it could show the last write."""
        written = self._last_write_at
        return (
            written is not None
            and now - written <= IN_FLIGHT_S
            and (charger_read_at is None or charger_read_at < written + CATCH_UP_S)
        )

    def guard(
        self,
        *,
        now: float,
        proposed_a: float,
        previous_a: float | None,
        requested_a: float | None,
        margin_a: float | None,
        charger_read_at: float | None,
        site_read_at: float | None,
        min_current_a: float = 0.0,
    ) -> GuardResult:
        """The proposal to hand on to the damper. `margin_a` is the most restrictive phase's headroom
        under the limit (negative: over it); `*_read_at` are the times the readings were taken."""
        if previous_a is None or proposed_a == previous_a:
            return GuardResult(proposed_a)
        if proposed_a > previous_a:
            if previous_a < min_current_a:
                # A start from a pause has its own rules (the resume); nothing to stop short of here.
                return GuardResult(proposed_a)
            return self._guard_raise(now, proposed_a, previous_a, requested_a, min_current_a)
        over_a = 0.0 if margin_a is None else max(0.0, -margin_a)
        if over_a > TRIM_MAX_OVER_A or margin_a is None:
            return GuardResult(proposed_a)
        if self.cut_on_reading(site_read_at):
            return GuardResult(previous_a, "held_same_reading")
        if not self._in_flight(now, charger_read_at):
            return GuardResult(proposed_a)
        if over_a <= 0.0:
            return GuardResult(previous_a, "held_step_in_flight")
        trimmed = previous_a - math.ceil(over_a + UP_MARGIN_A)
        if trimmed > proposed_a:
            return GuardResult(trimmed, "trimmed_overshoot")
        return GuardResult(proposed_a)

    def _guard_raise(
        self,
        now: float,
        proposed_a: float,
        previous_a: float,
        requested_a: float | None,
        min_current_a: float,
    ) -> GuardResult:
        target = proposed_a
        rule: GuardRule | None = None
        if requested_a is None or proposed_a < requested_a:
            # Held by the headroom, not by the request: stop short of the edge.
            target = proposed_a - UP_MARGIN_A
            rule = "up_margin"
        if (
            self._overshot_a is not None
            and self._overshot_until is not None
            and now < self._overshot_until
            and target > self._overshot_a - UP_MARGIN_A
        ):
            target = self._overshot_a - UP_MARGIN_A
            rule = "overshoot_backoff"
        if target <= previous_a or target < min_current_a:
            return GuardResult(previous_a, rule)
        return GuardResult(target, rule)

    def cut_on_reading(self, site_read_at: float | None) -> bool:
        """Whether the last cut was made on this site reading (taken at `site_read_at`, epoch seconds) or a later
        one: one reading, one cut. Never with an unknown time."""
        return (
            site_read_at is not None
            and self._last_cut_reading_at is not None
            and site_read_at <= self._last_cut_reading_at
        )

    def cut_took_on_reading(
        self,
        *,
        site_read_at: float | None,
        written_a: float | None,
        readings: Iterable[tuple[float | None, float | None]],
        written_at: float | None,
        over_read_at: Iterable[tuple[str, float | None]],
    ) -> bool:
        """Whether a cut on this site reading (taken at `site_read_at`) would be a cut again on the reading the last
        cut was made on (`cut_on_reading`) while the charger's own reading shows that cut took. `readings` are the
        charger's phases, each what it draws and when that was read; the cut went out at `written_at` and wrote
        `written_a`. A phase read since the cut shows it took when it draws at or below `written_a` plus
        `UP_MARGIN_A`; one read before the cut went out, or within `CUT_SHOWN_AFTER_S` of it, shows nothing of it (a
        charger writes its phases one at a time, and the site decides on each). Held when every phase read since
        the cut shows it took, and at least one was: a phase that still reads above what was written was not lowered
        by the cut, and is cut again at once. Never with an unknown time or value: the proof needs the cut's time.
        Never either while a phase over the limit (`over_read_at`, each phase with the time its reading was taken)
        has a reading newer than the cut's (`_newer_than_cut`): that reading shows an overload no cut was made on.
        Epoch seconds."""
        if not self.cut_on_reading(site_read_at) or written_a is None or written_at is None:
            return False
        if any(self._newer_than_cut(phase, read_at) for phase, read_at in over_read_at):
            return False
        shown = False
        for measured_a, read_at in readings:
            if measured_a is None or read_at is None:
                return False
            if read_at < written_at + CUT_SHOWN_AFTER_S:
                continue
            if measured_a > written_a + UP_MARGIN_A:
                return False
            shown = True
        return shown

    def _newer_than_cut(self, phase: str, read_at: float | None) -> bool:
        """Whether this phase's reading (taken at `read_at`) is newer than the one of it the last cut was made on;
        where that one is not known, than the cut's own reading. An unknown time is taken as newer."""
        if read_at is None:
            return True
        cut_at = self._cut_phase_read_at.get(phase)
        if cut_at is None:
            cut_at = self._last_cut_reading_at
        return cut_at is None or read_at > cut_at

    def note_cut_reading(
        self, site_read_at: float | None, phases_read_at: Mapping[str, float | None] | None = None
    ) -> None:
        """Remember the site reading a cut was made on where `note_write` cannot tell it was one: the first write
        of a session (nothing written before to compare with), a lowering its caller knows to be one.
        `phases_read_at` is when each phase's reading the cut was decided on was taken, read before the write went
        out (a phase that reported while it was on its way has a reading the cut never saw)."""
        if site_read_at is not None:
            self._last_cut_reading_at = site_read_at
            self._cut_phase_read_at = dict(phases_read_at or {})

    def note_write(
        self,
        *,
        now: float,
        previous_a: float | None,
        written_a: float,
        site_read_at: float | None,
    ) -> None:
        """Remember a write that went out: a step up starts its flight (and a cut after it is a first cut on its
        reading, whatever was cut on that reading before the step), a cut marks its reading, and a cut made while a
        step was in flight marks the stepped level as one that overshot."""
        if previous_a is None or written_a == previous_a:
            return
        self._last_write_at = now
        if written_a > previous_a:
            self._last_up_at = now
            self._last_cut_reading_at = None
            self._cut_phase_read_at = {}
            return
        if written_a < previous_a:
            self._last_cut_reading_at = site_read_at
            self._cut_phase_read_at = {}
            if self._last_up_at is not None and now - self._last_up_at <= IN_FLIGHT_S:
                self._overshot_a = previous_a
                self._overshot_until = now + OVERSHOOT_BACKOFF_S
            self._last_up_at = None

    def reset(self) -> None:
        self.__init__()


def charger_above_written(
    *,
    written_a: float | None,
    measured_a: float | None,
    charger_read_at: float | None,
    written_at: float | None,
    site_read_at: float | None = None,
) -> float | None:
    """For an overload only: the charger's measured current when it is at least a step (`UP_MARGIN_A`) above
    `written_a`, what was last written to it, on a reading taken at least `CATCH_UP_S` after that write (the
    charger had time to follow it), else `None`. The charger is then at more than anybody wrote, and a
    lowering must be measured from there, not from the value written. An older reading counts too once the site's
    own reading of the phase over the limit (`site_read_at`) was taken `STILL_OVER_S` or more after the write: a car
    at a steady current reports nothing new, and a lowering it followed would have. Times are epoch seconds."""
    if written_a is None or measured_a is None or charger_read_at is None:
        return None
    if (
        written_at is not None
        and charger_read_at < written_at + CATCH_UP_S
        and (site_read_at is None or site_read_at < written_at + STILL_OVER_S)
    ):
        return None
    if measured_a < written_a + UP_MARGIN_A:
        return None
    return measured_a
