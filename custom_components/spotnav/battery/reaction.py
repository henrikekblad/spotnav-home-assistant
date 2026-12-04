"""The battery's reaction margin: what the fuse guard keeps beyond `executor.HEADROOM_MARGIN_A` for a battery that
follows a power command slowly (SpotNav 3.0).

**Why.** The fuse guard sizes a grid charge to leave `HEADROOM_MARGIN_A` under the site's own safety margin on the
tightest phase (`executor/fuse.py`), and lowers it as soon as a look (`TICK_S`, or a reading of the site's meter,
`control/fuse_watch.py`) sees the room shrink. The battery then takes its time to follow: a Modbus plant within a
second or two, a cloud recipe in tens of seconds. Whatever the house adds on a phase meanwhile lands on the fuse. The
reaction margin is that rise, so the charge is sized to leave room for it, and the plan's charge cap
(`plan_shadow.charge_import_cap_kw`) counts the very same figure: the plan never schedules what the guard will not
let through.

**The battery's latency** (`ResponseLog`). Each change of a grid charge's rate that SpotNav writes (a start, a step
up or down, at least `MIN_STEP_KW`) is timed from the write, or from the meter's reading that made the guard lower it,
to the first fresh reading of the battery's own power within `SETTLED_KW` (or `SETTLED_SHARE` of the step, whichever
is more) of the new rate. A change that never settles within `MAX_WAIT_S` (the BMS tapers, the sun covers part of it,
a cap of the plant's own) says nothing of the latency and is dropped, as is one cut short by the next change. The
last `KEPT` latencies are kept per battery control, across a restart.

**The house's rise** (`HouseRise`). The house's own current per phase, as the learned phase peaks read it
(`site/phase_peaks.house_phase`: the site meter's current less the chargers' and the battery's own), sampled every
`phase_peaks.SAMPLE_S`, the last `RISE_KEEP_S` kept in memory. The rise over a window `w` is, for every sample, the
largest increase on any phase to the sample `w` later; the figure used is its `RISE_QUANTILE` (p99) over the samples
kept, read once `RISE_MIN_S` of them are there.

**The rule** (`reaction_margin_a`):

* `MIN_LATENCIES` latencies or more: with the p95 latency at most `LOOK_S` (the executor's own look: the guard is
  that late anyway, and `HEADROOM_MARGIN_A` is what covers a look), 0. Above it: the house's p99 rise over a window
  of the p95 latency, at most `MAX_MARGIN_A`; while too few samples of the house are kept, `SLOW_DEFAULT_A`.
* Fewer: by the recipe. A cloud recipe (`BrandControl.slow`) or one whose link is known to stall (a role with a
  read-back wait of `commands.READBACK_STALL_S` or more), `SLOW_DEFAULT_A`; any other local recipe, 0.

Pure: no Home Assistant import; times are epoch seconds or aware datetimes from the caller.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from ..core.clock import fixed_offset
from .commands import READBACK_STALL_S, BrandControl
from .tick import TICK_S

#: The executor's look (s, `runtime.TICK_S`): a battery that settles within it needs nothing beyond the guard's own.
LOOK_S: Final = TICK_S
#: Latencies kept per battery, and how many are needed before they decide.
KEPT: Final = 50
MIN_LATENCIES: Final = 10
#: A rate change smaller than this (kW) is not timed: within the meter's noise.
MIN_STEP_KW: Final = 0.5
#: Settled: the battery's power within the larger of these of the new rate (kW, share of the step).
SETTLED_KW: Final = 0.2
SETTLED_SHARE: Final = 0.1
#: A change not settled this long after (s) is dropped (`ResponseLog`).
MAX_WAIT_S: Final = 300.0
#: A battery reading older than this (s) does not settle a change: its time says nothing of when the plant moved.
READING_MAX_AGE_S: Final = 30.0
#: The house's samples kept (s), the least span before the rise is read (s), and the quantile used.
RISE_KEEP_S: Final = 2 * 86400.0
RISE_MIN_S: Final = 6 * 3600.0
RISE_QUANTILE: Final = 0.99
#: The rise is worked out again at most this often (s): the samples change slowly.
RISE_REFRESH_S: Final = 600.0
#: The most the reaction margin adds (A per phase), and what it adds for a slow recipe not measured yet.
MAX_MARGIN_A: Final = 4.0
SLOW_DEFAULT_A: Final = 2.0

#: Why the margin is what it is (the diagnostics' `reason`).
WHY_MEASURED_FAST: Final = "measured_fast"
WHY_MEASURED_SLOW: Final = "measured_slow"
WHY_MEASURED_NO_HOUSE: Final = "measured_slow_no_house_samples"
WHY_LOCAL_DEFAULT: Final = "local_recipe_default"
WHY_SLOW_DEFAULT: Final = "slow_recipe_default"
WHY_NO_RECIPE: Final = "no_recipe"


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def quantile(values: Iterable[float], share: float) -> float | None:
    """The `share` quantile of `values` (nearest rank, the higher of two), `None` when there are none."""
    ordered = sorted(values)
    if not ordered:
        return None
    rank = min(len(ordered) - 1, max(0, math.ceil(share * len(ordered)) - 1))
    return ordered[rank]


@dataclass(slots=True)
class _Pending:
    at: datetime
    target_kw: float
    from_kw: float


@dataclass(slots=True)
class ResponseLog:
    """How long the battery took to follow SpotNav's rate changes (see the module). Kept across a restart."""

    latencies: deque[float] = field(default_factory=lambda: deque(maxlen=KEPT))
    pending: _Pending | None = None
    dropped: int = 0

    def wrote(self, at: datetime, target_kw: float, from_kw: float | None) -> None:
        """A new rate (kW, + charge) was written, timed from `at`; the battery read `from_kw` before it. A change
        still pending is dropped (cut short), and one too small (or from an unknown power) is not timed."""
        if self.pending is not None:
            self.dropped += 1
            self.pending = None
        if not _finite(target_kw) or from_kw is None or not _finite(from_kw):
            return
        if abs(target_kw - from_kw) < MIN_STEP_KW:
            return
        # Timed in real seconds, also over a change of the local hour (`core/clock.fixed_offset`).
        self.pending = _Pending(fixed_offset(at), float(target_kw), float(from_kw))

    def cancel(self) -> None:
        """The command ended (a hand-back, another action): what is pending says nothing."""
        if self.pending is not None:
            self.dropped += 1
            self.pending = None

    def observe(self, now: datetime, power_kw: float | None, age_s: float | None = 0.0) -> float | None:
        """A reading of the battery's power (kW, + charge) at `now`, `age_s` old: the latency (s) when it settles the
        pending change, else `None`."""
        pending = self.pending
        if pending is None:
            return None
        elapsed = (fixed_offset(now) - pending.at).total_seconds()
        if elapsed > MAX_WAIT_S:
            self.cancel()
            return None
        if power_kw is None or not _finite(power_kw) or (age_s is not None and age_s > READING_MAX_AGE_S):
            return None
        tolerance = max(SETTLED_KW, SETTLED_SHARE * abs(pending.target_kw - pending.from_kw))
        if abs(power_kw - pending.target_kw) > tolerance:
            return None
        latency = max(0.0, elapsed - (age_s or 0.0))
        self.latencies.append(latency)
        self.pending = None
        return latency

    def p(self, share: float) -> float | None:
        return quantile(self.latencies, share)

    def as_dict(self) -> dict[str, Any]:
        return {"latencies": [round(value, 1) for value in self.latencies], "dropped": self.dropped}

    @classmethod
    def from_dict(cls, raw: Any) -> ResponseLog:
        """Read as untrusted: anything that is not a finite latency of at least 0 is left out."""
        log = cls()
        if not isinstance(raw, dict):
            return log
        values = raw.get("latencies")
        if isinstance(values, list):
            log.latencies.extend(
                float(value) for value in values[-KEPT:] if _finite(value) and 0 <= value <= MAX_WAIT_S
            )
        dropped = raw.get("dropped")
        log.dropped = int(dropped) if _finite(dropped) and dropped >= 0 else 0
        return log


@dataclass(slots=True)
class HouseRise:
    """The house's own current per phase, sampled, and its rise over a window (see the module). Memory only."""

    samples: deque[tuple[float, float, float, float]] = field(default_factory=deque)
    _cache: dict[float, tuple[float, float | None]] = field(default_factory=dict)

    def add(self, now: float, house_a: tuple[float, float, float] | None) -> None:
        """One sample at `now` (epoch s); a sample without the house's current per phase breaks no window but adds
        nothing."""
        if house_a is None or not all(_finite(value) for value in house_a):
            return
        self.samples.append((float(now), float(house_a[0]), float(house_a[1]), float(house_a[2])))
        while self.samples and now - self.samples[0][0] > RISE_KEEP_S:
            self.samples.popleft()

    def span_s(self) -> float:
        return self.samples[-1][0] - self.samples[0][0] if len(self.samples) > 1 else 0.0

    def rise_a(self, window_s: float, now: float | None = None) -> float | None:
        """The `RISE_QUANTILE` of the largest rise on any phase over `window_s` (A, at least 0), `None` while fewer
        than `RISE_MIN_S` of samples are kept. Each sample is paired with the first one at least `window_s` later,
        within half a window more (a gap pairs nothing)."""
        if self.span_s() < RISE_MIN_S or window_s <= 0:
            return None
        key = round(window_s, 1)
        cached = self._cache.get(key)
        if cached is not None and now is not None and now - cached[0] < RISE_REFRESH_S:
            return cached[1]
        rows = list(self.samples)
        rises: list[float] = []
        later = 0
        slack = window_s * 0.5 + 1.0
        for index, row in enumerate(rows):
            later = max(later, index + 1)
            while later < len(rows) and rows[later][0] - row[0] < window_s:
                later += 1
            if later >= len(rows):
                break
            other = rows[later]
            if other[0] - row[0] > window_s + slack:
                continue
            rises.append(max(other[1] - row[1], other[2] - row[2], other[3] - row[3], 0.0))
        value = quantile(rises, RISE_QUANTILE)
        if now is not None:
            # One window kept: the p95 latency moves by a write now and then, never back and forth.
            self._cache = {key: (now, value)}
        return value


def known_slow(control: BrandControl | None) -> bool:
    """A recipe whose writes are slow by its own metadata: a cloud (`BrandControl.slow`), or a link known to stall
    (a role's read-back wait at least `commands.READBACK_STALL_S`)."""
    if control is None:
        return True
    if control.slow:
        return True
    return any((role.readback_s or 0.0) >= READBACK_STALL_S for role in control.roles)


@dataclass(frozen=True, slots=True)
class Margin:
    """The reaction margin (A per phase) and why, for the guard and the diagnostics."""

    margin_a: float
    reason: str
    p50_s: float | None = None
    p95_s: float | None = None
    samples: int = 0
    rise_a: float | None = None

    def as_dict(self) -> dict[str, Any]:
        def r(value: float | None) -> float | None:
            return None if value is None else round(value, 2)

        return {
            "margin_a": round(self.margin_a, 2), "reason": self.reason, "latency_p50_s": r(self.p50_s),
            "latency_p95_s": r(self.p95_s), "latency_samples": self.samples, "house_rise_a": r(self.rise_a),
            "look_s": LOOK_S, "max_margin_a": MAX_MARGIN_A,
        }


def reaction_margin_a(
    log: ResponseLog, rise: HouseRise | None, control: BrandControl | None, now: float | None = None
) -> Margin:
    """The reaction margin by the rule (see the module)."""
    count = len(log.latencies)
    p50, p95 = log.p(0.5), log.p(0.95)
    if count >= MIN_LATENCIES and p95 is not None:
        if p95 <= LOOK_S:
            return Margin(0.0, WHY_MEASURED_FAST, p50, p95, count)
        house = None if rise is None else rise.rise_a(p95, now)
        if house is None:
            return Margin(SLOW_DEFAULT_A, WHY_MEASURED_NO_HOUSE, p50, p95, count)
        return Margin(min(max(house, 0.0), MAX_MARGIN_A), WHY_MEASURED_SLOW, p50, p95, count, house)
    if control is None:
        return Margin(SLOW_DEFAULT_A, WHY_NO_RECIPE, p50, p95, count)
    if known_slow(control):
        return Margin(SLOW_DEFAULT_A, WHY_SLOW_DEFAULT, p50, p95, count)
    return Margin(0.0, WHY_LOCAL_DEFAULT, p50, p95, count)
