"""A stamp of a gap after a clock step back: the one bound, so no gap holds for as long as the step.

A gap measured from a stamp (a safety stop's, the battery's hand-back) counts a stamp after now as not yet elapsed:
a small step back (an NTP correction) neither skips nor shortens the gap. A big one (the clock back to 1970 after an
RTC failure) would hold until the clock is back where the stamp was, possibly never. So a stamp further in the
future than its gap (and `CLOCK_STEP_TOLERANCE_S`) is taken as stamped when the step is seen: the hold lasts one gap
from then. Pure: the caller keeps the returned stamp (persisted where its stamp is), so the gap runs out once.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Final

#: How far past its gap a stamp may lie in the future and still count strictly (seconds).
CLOCK_STEP_TOLERANCE_S: Final = 60.0


def stamp_after_step_back(stamp: datetime | None, now: datetime, gap_s: float) -> datetime | None:
    """`stamp`, or `now` when it lies after `now` by more than `gap_s` plus `CLOCK_STEP_TOLERANCE_S` (the clock
    stepped back further than the gap the stamp starts). A stamp less far in the future is kept: its gap runs until
    the clock reaches the stamp and the gap after it."""
    if stamp is None or stamp - now <= timedelta(seconds=gap_s + CLOCK_STEP_TOLERANCE_S):
        return stamp
    return now
