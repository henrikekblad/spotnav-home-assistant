"""A stamp of a gap after a clock step back: the one bound, so no gap holds for as long as the step. Also a local
time made safe to count with over a change of the local hour (`fixed_offset`).

A gap measured from a stamp (a safety stop's, the battery's hand-back) counts a stamp after now as not yet elapsed:
a small step back (an NTP correction) neither skips nor shortens the gap. A big one (the clock back to 1970 after an
RTC failure) would hold until the clock is back where the stamp was, possibly never. So a stamp further in the
future than its gap (and `CLOCK_STEP_TOLERANCE_S`) is taken as stamped now, but only once it has been seen
that far ahead for `CLOCK_STEP_SETTLE_S` in a row: a host without a real-time clock boots on its last saved clock (up to about
half an hour old) and NTP steps it forward seconds later, and a stamp re-stamped at boot would read as long past
after that step, cutting the gap short. Until then the stamp counts strictly (the gap holds), so the hold lasts one
gap from the first look after the settle time. The caller keeps the returned stamp (persisted where its stamp is),
so the gap runs out once.

When a stamp was first seen too far ahead is kept here in memory, by the stamp and its gap, for the process only (a restart
observes afresh, which only holds longer): the one state of this module, bounded by `_AHEAD_SEEN_MAX`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Final

#: How far past its gap a stamp may lie in the future and still count strictly (seconds).
CLOCK_STEP_TOLERANCE_S: Final = 60.0
#: How long a stamp must be seen too far ahead, by the clock that reads it, before it is taken as stamped now
#: (seconds): longer than an NTP step after a boot on a stale clock takes.
CLOCK_STEP_SETTLE_S: Final = 60.0

_AHEAD_SEEN_MAX: Final = 64
#: (Stamp, gap) -> the clock's reading when it was first seen too far ahead (in a row).
_ahead_seen: dict[tuple[datetime, float], datetime] = {}


def stamp_after_step_back(stamp: datetime | None, now: datetime, gap_s: float) -> datetime | None:
    """`stamp`, or `now` once it has lain after the clock by more than `gap_s` plus
    `CLOCK_STEP_TOLERANCE_S` for `CLOCK_STEP_SETTLE_S` in a row (the clock stepped back further than the gap the
    stamp starts, and stayed so). A stamp less far in the future, or not yet so for that long, is kept: its gap runs
    until the clock reaches the stamp and the gap after it."""
    if stamp is None:
        return None
    key = (stamp, gap_s)
    if stamp - now <= timedelta(seconds=gap_s + CLOCK_STEP_TOLERANCE_S):
        _ahead_seen.pop(key, None)
        return stamp
    first = _ahead_seen.get(key)
    if first is None or now < first:
        # First seen too far ahead, or the clock stepped back again since: the settle time starts now.
        if first is None and len(_ahead_seen) >= _AHEAD_SEEN_MAX:
            _ahead_seen.pop(next(iter(_ahead_seen)))
        _ahead_seen[key] = now
        return stamp
    if now - first < timedelta(seconds=CLOCK_STEP_SETTLE_S):
        return stamp
    # Stamped at this look (the callers look every few seconds): the gap runs one gap from it. What is kept of the
    # stamp stays (several stamps of one value are rebased in one pass) until the clock passes it or newer stamps push
    # it out.
    return now


def fixed_offset(now: datetime) -> datetime:
    """`now` as the same moment and the same local reading with a fixed offset from UTC. Two local times of one zone
    (`dt_util.now()`) are subtracted and compared by the clock on the wall, so a wait counted between them is an hour
    long or short over a change of the local hour; times with fixed offsets are subtracted and compared as moments.
    The date and the text (`isoformat`) stay the local ones. One that has a fixed offset already, or none at all, is
    returned as it is."""
    offset = now.utcoffset()
    if offset is None or isinstance(now.tzinfo, timezone):
        return now
    return now.astimezone(timezone(offset))


def forget_step_backs() -> None:
    """Drop what is kept of stamps seen too far ahead (a test's fresh start)."""
    _ahead_seen.clear()
