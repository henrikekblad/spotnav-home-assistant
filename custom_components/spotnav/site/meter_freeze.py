"""A grid meter that keeps reporting the same values while SpotNav's own loads move: frozen, so stale.

The age rules (`site_capacity.classify_phase_liveness`, `site/meter_cadence.py`) accept a reading that Home Assistant
keeps hearing from although its value no longer changes (`confirmed_unchanged`): a flat sensor is no fault. A meter
whose link re-serves a cached value (a cloud integration stuck on its last sample, a Modbus read answered from cached
registers) looks the same, for as long as it lasts, and load balancing would go on deciding on a value that is no
longer measured. This tells the two apart with the one thing SpotNav knows for sure: what its own loads did.

**Frozen** when, since the meter's values last changed,

* SpotNav's own measured power (`MeterLook.own_w`: every charger's measured current over its phases, plus the home
  battery's charge power, signed, where one is set up) moved by at least `STEP_W`, and stayed moved;
* every entity the meter is read from (each phase's, the voltage and the reactive or apparent power where the site
  reads them, the total grid power) kept its value: none was updated (`MeterLook.changed_at`, the newest
  `last_updated`, which an unchanged re-report leaves alone);
* Home Assistant still heard from the meter `MIN_REPORTS` times after that move, over at least `MIN_S`: a meter
  that stopped reporting is stale by its age already, and a slow meter (a cloud meter reporting every minute) needs
  as many of its own reports, however long they take.

What keeps a live meter from being taken for a frozen one:

* **A home battery holding the grid.** A battery that covers the house holds the grid's reading still while a car
  starts: an unchanged grid is then normal. The battery's own power is in the balance, so a car's +3 kW against
  the battery's -3 kW is no move. A battery set up for the site whose power cannot be read gives no judgement at
  all (`own_w` is `None`).
* **A battery SpotNav is not told of**, or a meter that rounds a held grid to nothing: a reading at about zero on
  every phase (`NEAR_ZERO_A`) is not judged unless the site also reads the phases' voltage, which moves on any live
  meter.
* **A coarse meter**: `STEP_W` is more than two whole amperes on a phase even when the move is spread over three.
* **The sun or the house** move the meter, which only makes it change.
* **A charger's reading that comes and goes**: the phases each own reading is known on (`MeterLook.own_shape`)
  are part of the balance; when they change the balance starts again.

Once frozen it stays frozen until any of the meter's entities is updated: holding the chargers at their minimum, which
moves SpotNav's own power back, says nothing of the meter. Pure: the controller feeds what it read.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

#: SpotNav's own power must have moved by this much (W) since the meter last changed.
STEP_W: Final = 1500.0
#: The move must have lasted this long (s) before the meter is taken for frozen.
MIN_S: Final = 30.0
#: Reports of the meter (unchanged) needed after the move.
MIN_REPORTS: Final = 3
#: A phase reading this little (A, magnitude) is "about zero": a held grid, judged only with the voltage read.
NEAR_ZERO_A: Final = 1.0
#: The episodes kept for the diagnostics (and so the nightly beta report): the latest ones.
EPISODES_KEPT: Final = 20


class Episodes:
    """The latest frozen episodes, each with what the rule saw: when it began and ended, how long it lasted, and the
    detail its owner noted (the entities and their values, how far SpotNav's own power moved, the meter's cadence).
    Field data to judge false positives by; never decides anything."""

    def __init__(self, kept: int = EPISODES_KEPT) -> None:
        self.count = 0
        self._items: deque[dict[str, Any]] = deque(maxlen=kept)
        self._open: dict[str, Any] | None = None

    def start(self, now: datetime, detail: Mapping[str, Any]) -> None:
        self.count += 1
        self._open = {"started_at": now.isoformat(), "ended_at": None, "duration_s": None, **detail}
        self._items.append(self._open)

    def note(self, detail: Mapping[str, Any]) -> None:
        """More detail for the episode under way (none: nothing)."""
        if self._open is not None:
            self._open.update(detail)

    def end(self, now: datetime, started: datetime) -> None:
        if self._open is not None:
            self._open["ended_at"] = now.isoformat()
            self._open["duration_s"] = round(max(0.0, (now - started).total_seconds()))
            self._open = None

    def snapshot(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._items]


@dataclass(frozen=True, slots=True)
class MeterLook:
    """What the controller read of the meter and of SpotNav's own loads, once a recompute."""

    #: The newest `last_updated` of the meter's entities; `None` when one has no state.
    changed_at: datetime | None
    #: The instants Home Assistant heard from the meter's entities (`last_reported`, changed or not), any order.
    reports: Sequence[datetime]
    #: SpotNav's own measured power (W, + draw): the chargers' currents and the battery's charge; `None` unknown.
    own_w: float | None
    #: Which readings `own_w` is made of (per charger the phases it is known on, and the battery's): a balance
    #: over other readings is no balance with the last one.
    own_shape: Hashable = None
    #: Whether a held grid can be told from a frozen meter: a phase reads more than `NEAR_ZERO_A`, or the
    #: phases' voltage is read.
    judgeable: bool = True


class MeterFreezeWatch:
    """The frozen-meter rule (see the module), one per site."""

    def __init__(self) -> None:
        self._changed_at: datetime | None = None
        self._ref_w: float | None = None
        self._shape: Hashable = None
        self._step_at: datetime | None = None
        self._step_w: float = 0.0
        #: Since when the meter is taken for frozen; `None` while it is not.
        self.frozen_since: datetime | None = None
        #: How many times it was, since the site loaded, and the latest of them (`Episodes`).
        self.episodes = 0
        self.log = Episodes()
        #: When the last episode ended, and how long it lasted (s).
        self.cleared_at: datetime | None = None
        self.last_duration_s: float | None = None

    @property
    def frozen(self) -> bool:
        return self.frozen_since is not None

    def _rebase(self, look: MeterLook) -> None:
        self._ref_w = look.own_w
        self._shape = look.own_shape
        self._step_at = None
        self._step_w = 0.0

    def observe(self, now: datetime, look: MeterLook) -> bool:
        """Note one look; whether the meter is taken for frozen now. Returns `True` only while frozen."""
        if look.changed_at is None:
            # An entity with no state: the meter's own missing reading decides (missing, not frozen).
            self._changed_at = None
            self._rebase(look)
            self._clear(now)
            return False
        if look.changed_at != self._changed_at:
            self._changed_at = look.changed_at
            self._rebase(look)
            self._clear(now)
            return False
        if self.frozen:
            return True
        if not look.judgeable or look.own_w is None or self._ref_w is None or look.own_shape != self._shape:
            self._rebase(look)
            return False
        moved = look.own_w - self._ref_w
        if abs(moved) < STEP_W:
            self._step_at = None
            self._step_w = 0.0
            return False
        if self._step_at is None:
            self._step_at = now
        self._step_w = moved
        heard = sum(1 for reported in set(look.reports) if reported > self._step_at)
        if heard >= MIN_REPORTS and (now - self._step_at).total_seconds() >= MIN_S:
            self.frozen_since = now
            self.episodes += 1
            self.log.start(now, {
                "own_ref_w": round(self._ref_w),
                "own_w": round(look.own_w),
                "own_moved_w": round(moved),
                "moved_for_s": round((now - self._step_at).total_seconds()),
                "reports_after_move": heard,
                "unchanged_since": look.changed_at.isoformat(),
            })
            return True
        return False

    def _clear(self, now: datetime) -> None:
        if self.frozen_since is None:
            return
        self.last_duration_s = max(0.0, (now - self.frozen_since).total_seconds())
        self.cleared_at = now
        self.log.end(now, self.frozen_since)
        self.frozen_since = None

    @property
    def step_w(self) -> float:
        """How far SpotNav's own power had moved when the meter was last judged (W)."""
        return self._step_w

    def snapshot(self) -> dict[str, Any]:
        """For the diagnostics."""
        return {
            "frozen": self.frozen,
            "frozen_since": None if self.frozen_since is None else self.frozen_since.isoformat(),
            "episodes": self.episodes,
            "own_moved_w": round(self._step_w),
            "last_cleared_at": None if self.cleared_at is None else self.cleared_at.isoformat(),
            "last_duration_s": None if self.last_duration_s is None else round(self.last_duration_s),
            "recent": self.log.snapshot(),
        }
