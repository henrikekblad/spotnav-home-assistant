"""The safety notices, pure: a protection SpotNav runs that cannot be verified (the owner's decision of 2026-11-30).

Each control says what it cannot verify as `SafetyCase`s, from its own state after its own retries have failed (never
from one lost answer: `loads/hold_part.HoldPart.hard_failed`, the water heater's ons not seen, the relay's openings
that failed, the battery executor's restore attempts). `step` turns the cases standing now into what the phones are
told (`notifications/safety_notice.py` sends it):

* **once per occurrence**: a case is told when it first stands;
* **a reminder once a day** while it lasts (`REMIND`);
* **it clears itself**: a case that has not stood for `CLEAR_AFTER` is taken off the phones and forgotten (a case that
  blinks between two of a control's retries is one occurrence, not two);
* a case that can wait (`URGENT` does not name it) is not told at night: it is told at the first look in the daytime
  if it still stands.

The codes are also the card's and the app's (`{case}` in the heat answer's `safety` notes).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Final

from ..core.parse import aware_instant

#: The spa's water is at or below its frost floor and the heat does not come on (`spa/control.py`).
CASE_SPA_FROST: Final = "spa_frost"
#: The water heater's full heat was not seen within the give-up's limit (`heat/water_heater.Rules.gave_up`).
CASE_LEGIONELLA: Final = "legionella"
#: The pool's heat pump is on without circulation and its off does not show (`pool/control.py`).
CASE_POOL_NO_FLOW: Final = "pool_no_flow"
#: The sauna is on after its lock, its longest run or its hand-back, and its off does not show.
CASE_SAUNA_ON: Final = "sauna_on"
#: The water heater has been held off past `water_heater.MAX_OFF` and its on does not show.
CASE_WATER_HEATER_OFF: Final = "water_heater_off"
#: The heat pump's lowering (contact A) or raise (contact B) is still closed after its openings failed.
CASE_RELAY_LOWERED: Final = "relay_lowered"
CASE_RELAY_RAISED: Final = "relay_raised"
#: A contact SpotNav held closed was let go: removed, replaced under its entity id, or it would not open.
CASE_RELAY_LEFT: Final = "relay_left"
#: A grid charge under the accepted HA-down risk whose hand-back after lost contact is not read back.
CASE_BATTERY_CONTACT: Final = "battery_contact"
#: A grid charge under the accepted HA-down risk whose hand-back was given up.
CASE_BATTERY_STOP: Final = "battery_stop"
#: A charger whose own current cannot be read and that load balancing therefore lowered or paused.
CASE_CHARGER_UNREAD: Final = "charger_unread"

CASES: Final = (
    CASE_SPA_FROST,
    CASE_LEGIONELLA,
    CASE_POOL_NO_FLOW,
    CASE_SAUNA_ON,
    CASE_WATER_HEATER_OFF,
    CASE_RELAY_LOWERED,
    CASE_RELAY_RAISED,
    CASE_RELAY_LEFT,
    CASE_BATTERY_CONTACT,
    CASE_BATTERY_STOP,
    CASE_CHARGER_UNREAD,
)
#: Told at once, also at night: frost, a pump without water, a sauna left on, a heat pump held lowered, a battery
#: charging unguarded. The others (the water heater, a raise, a charger at its minimum) wait for the daytime.
URGENT: Final = frozenset(
    {CASE_SPA_FROST, CASE_POOL_NO_FLOW, CASE_SAUNA_ON, CASE_RELAY_LOWERED, CASE_RELAY_LEFT, CASE_BATTERY_CONTACT, CASE_BATTERY_STOP}
)
#: The cases the battery's own status carries too (the house card).
BATTERY_CASES: Final = frozenset({CASE_BATTERY_CONTACT, CASE_BATTERY_STOP})

#: A standing case is told again this often.
REMIND: Final = timedelta(days=1)
#: A case must have been gone this long before it is cleared.
CLEAR_AFTER: Final = timedelta(minutes=3)


@dataclass(frozen=True, slots=True)
class SafetyCase:
    """One protection that cannot be verified now. `key` tells two of one code apart (two relays); `name` is the
    device's name for the message; `charger` the charger it is about (only the phones that follow it are told)."""

    code: str
    name: str | None = None
    key: str | None = None
    charger: str | None = None

    @property
    def id(self) -> str:
        return self.code if self.key is None else f"{self.code}:{self.key}"


@dataclass(frozen=True, slots=True)
class Row:
    """A case as kept: since when it stands, when it was last told, since when it has not stood, and the Companion
    services it is on (where it is taken off)."""

    case: SafetyCase
    since: datetime
    told_at: datetime | None = None
    gone_since: datetime | None = None
    phones: tuple[str, ...] = ()

    def stored(self) -> dict[str, Any]:
        return {
            "code": self.case.code,
            "name": self.case.name,
            "key": self.case.key,
            "charger": self.case.charger,
            "since": self.since.isoformat(),
            "told_at": None if self.told_at is None else self.told_at.isoformat(),
            "phones": list(self.phones),
        }

    @classmethod
    def from_stored(cls, raw: Any) -> Row | None:
        """A kept row, or `None` for one that cannot be read or whose case this release does not know."""
        if not isinstance(raw, Mapping):
            return None
        code, since = raw.get("code"), aware_instant(raw.get("since"))
        if code not in CASES or since is None:
            return None

        def text(key: str) -> str | None:
            value = raw.get(key)
            return value if isinstance(value, str) and value else None

        phones = raw.get("phones")
        return cls(
            SafetyCase(code, text("name"), text("key"), text("charger")),
            since,
            aware_instant(raw.get("told_at")),
            None,
            tuple(item for item in phones if isinstance(item, str)) if isinstance(phones, list) else (),
        )


@dataclass(frozen=True, slots=True)
class Step:
    """One look's outcome: the rows to keep, the cases to tell now (`True`: a reminder) and the rows to take off."""

    rows: dict[str, Row]
    tell: tuple[tuple[SafetyCase, bool], ...] = ()
    clear: tuple[Row, ...] = field(default=())


def step(rows: Mapping[str, Row], cases: Iterable[SafetyCase], now: datetime, *, quiet: bool) -> Step:
    """What to tell and take off at `now` (see the module). `quiet`: the night's quiet hours. The caller marks a case
    told (`told`) once it was, so one the phones could not be told of is tried again at the next look."""
    standing = {case.id: case for case in cases}
    kept: dict[str, Row] = {}
    tell: list[tuple[SafetyCase, bool]] = []
    clear: list[Row] = []
    for key, row in rows.items():
        if key in standing:
            continue
        gone = row.gone_since if row.gone_since is not None and row.gone_since <= now else now
        if now - gone >= CLEAR_AFTER:
            clear.append(row)
        else:
            kept[key] = replace(row, gone_since=gone)
    for key, case in standing.items():
        row = rows.get(key)
        # The name may change while it stands (a renamed entity); when it began does not.
        row = Row(case, now) if row is None else replace(row, case=case, gone_since=None)
        kept[key] = row
        waits = quiet and case.code not in URGENT
        if row.told_at is None:
            if not waits:
                tell.append((case, False))
        elif not timedelta(0) <= now - row.told_at < REMIND and not waits:
            tell.append((case, True))
    return Step(kept, tuple(tell), tuple(clear))


def told(rows: Mapping[str, Row], case: SafetyCase, now: datetime, phones: tuple[str, ...]) -> dict[str, Row]:
    """`rows` with `case` told at `now` on `phones` (the ones it was on before stay: each is taken off at the end)."""
    out = dict(rows)
    row = out.get(case.id)
    if row is not None:
        out[case.id] = replace(row, told_at=now, phones=tuple(dict.fromkeys((*row.phones, *phones))))
    return out
