"""The main fuse exceeded while load balancing is off: one notice the person can act on.

A site whose load balancing is off guards nothing, and some sites ran for hours above their main fuse that way (or
with the fuse set too low). The site hands each recompute's reading here (`observe`): the meter's current per phase
as load balancing takes it, the main fuse as set, and whether load balancing is on.

* **Sustained, not a spike.** A phase counts once it has read above the fuse for `SUSTAIN` without a break (a reading
  at or below it, or no usable reading, starts it over). The peak of that stretch is kept.
* **One notice.** It names the phase with the highest peak, that peak and the fuse. A new stretch while it stands only
  raises the peak shown and keeps it standing; it is never told twice. After one has cleared, a new one comes no
  sooner than `NEW_NOTICE_GAP` after the last one began (never more than one a day).
* **It clears itself**: load balancing turned on, the main fuse's setting changed, or `CLEAR_AFTER` without a new
  stretch above the fuse.

No setting: the fuse and the load balancing switch are the person's own. Pure; the site keeps it in its store.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import logging
import math
from typing import Any, Final

from ..core.parse import aware_instant

_LOGGER = logging.getLogger(__name__)

#: How long a phase must read above the main fuse without a break to count.
SUSTAIN: Final = timedelta(minutes=2)
#: Without a new stretch above the fuse for this long, the notice clears.
CLEAR_AFTER: Final = timedelta(days=7)
#: A new notice comes no sooner than this after the last one began.
NEW_NOTICE_GAP: Final = timedelta(days=1)
#: While the notice stands, a later stretch is saved at most this often unless its peak is higher.
_SAVE_EVERY: Final = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class FuseNotice:
    """What the notice says: the phase, its peak (A) and the main fuse (A); when it began and was last seen."""

    phase: str
    peak_a: float
    fuse_a: float
    first_at: datetime
    last_at: datetime


class FuseExceededWatch:
    """See the module."""

    def __init__(self) -> None:
        self.notice: FuseNotice | None = None
        #: When the last notice began (the day's gate), kept after it clears.
        self.last_began: datetime | None = None
        self._above_since: dict[str, datetime] = {}
        self._run_peak: dict[str, float] = {}
        self._saved_last_at: datetime | None = None

    def observe(
        self, now: datetime, currents: Mapping[str, float | None] | None, fuse_a: float | None, lb_on: bool,
    ) -> bool:
        """One recompute's reading (`currents` `None`: no usable measurement). Whether what is kept changed."""
        changed = self._clear(now, fuse_a, lb_on)
        if lb_on or fuse_a is None or not math.isfinite(fuse_a) or fuse_a <= 0 or currents is None:
            self._above_since.clear()
            self._run_peak.clear()
            return changed
        for phase, value in currents.items():
            if value is None or not math.isfinite(value) or value <= fuse_a:
                self._above_since.pop(phase, None)
                self._run_peak.pop(phase, None)
                continue
            since = self._above_since.setdefault(phase, now)
            self._run_peak[phase] = max(self._run_peak.get(phase, value), value)
            if now - since >= SUSTAIN:
                changed = self._exceeded(now, phase, self._run_peak[phase], fuse_a) or changed
        return changed

    def _clear(self, now: datetime, fuse_a: float | None, lb_on: bool) -> bool:
        notice = self.notice
        if notice is None:
            return False
        if lb_on:
            why = "load balancing is on"
        elif fuse_a is None or not math.isclose(fuse_a, notice.fuse_a):
            why = "the main fuse's setting changed"
        elif now - notice.last_at >= CLEAR_AFTER:
            why = "no new stretch above the fuse for a week"
        else:
            return False
        self.notice = None
        self._saved_last_at = None
        _LOGGER.info("SpotNav site: the main fuse notice cleared: %s", why)
        return True

    def _exceeded(self, now: datetime, phase: str, peak_a: float, fuse_a: float) -> bool:
        notice = self.notice
        if notice is not None:
            raised = peak_a > notice.peak_a
            self.notice = replace(
                notice, last_at=now, **({"phase": phase, "peak_a": round(peak_a, 1)} if raised else {})
            )
            if raised or self._saved_last_at is None or now - self._saved_last_at >= _SAVE_EVERY:
                self._saved_last_at = now
                return True
            return False
        if self.last_began is not None and now - self.last_began < NEW_NOTICE_GAP:
            return False
        self.notice = FuseNotice(phase, round(peak_a, 1), fuse_a, now, now)
        self.last_began = now
        self._saved_last_at = now
        _LOGGER.warning(
            "SpotNav site: the grid current on %s read %.1f A, above the main fuse of %g A, for %s or more while load"
            " balancing is off", phase, peak_a, fuse_a, SUSTAIN,
        )
        return True

    def as_dict(self) -> dict[str, Any]:
        notice = self.notice
        return {
            "notice": None if notice is None else {
                "phase": notice.phase, "peak_a": notice.peak_a, "fuse_a": notice.fuse_a,
                "first_at": notice.first_at.isoformat(), "last_at": notice.last_at.isoformat(),
            },
            "last_began": None if self.last_began is None else self.last_began.isoformat(),
        }

    def load(self, raw: Any) -> None:
        """From the store, read as untrusted: anything malformed is no notice."""
        if not isinstance(raw, dict):
            return
        self.last_began = aware_instant(raw.get("last_began"))
        stored = raw.get("notice")
        if not isinstance(stored, dict):
            return
        phase, peak, fuse = stored.get("phase"), stored.get("peak_a"), stored.get("fuse_a")
        first_at, last_at = aware_instant(stored.get("first_at")), aware_instant(stored.get("last_at"))
        if (
            isinstance(phase, str)
            and isinstance(peak, (int, float))
            and not isinstance(peak, bool)
            and isinstance(fuse, (int, float))
            and not isinstance(fuse, bool)
            and first_at is not None
            and last_at is not None
        ):
            self.notice = FuseNotice(phase, float(peak), float(fuse), first_at, last_at)
            self._saved_last_at = last_at

    def snapshot(self) -> dict[str, Any] | None:
        """The notice for the card's status (`fuse_exceeded_lb_off`), else `None`."""
        notice = self.notice
        if notice is None:
            return None
        return {"phase": notice.phase, "peak_a": notice.peak_a, "fuse_a": notice.fuse_a,
                "since": notice.first_at.isoformat(), "last_at": notice.last_at.isoformat()}
