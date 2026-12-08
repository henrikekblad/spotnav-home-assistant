"""One charger's charge session as one frozen record: who owns the charge and which person intent holds.

Pure: no Home Assistant imports. Today the same facts live in about fifteen fields across
`ChargingController`, `WindowHold` and the Auto settings' pause (`plans/research_integrations/
charger_state_machine_2026-10-04.md`, section 1); this record names each once:

* `plugged`: the last connection the charger stated in so many words (`None` until one is known, as after a
  restart: a status that says nothing is never a plug-in or an unplug).
* `owner`: who owns the charge that runs (or would run): nobody, a plan window, the sun, a person (their
  Start under the boundary), the charger by itself, a top-off past the plan's last window, or a Charge-now
  start that came in through the controller with no boundary (a button with no Auto, a webhook start), or the
  car's minimum charge level (`min_soc`: its known state of charge is below the floor set for it), or a charge to the
  car's own limit that the car ended by itself, left on for the car's own use (`left_on`: preconditioning, cell
  balancing) until the unplug, a person's Stop or the next plan's window. `left_on` is memory only: the stored record
  keeps it as nobody's (`to_store`), so a restart reads the charge as one nobody here started.
* `manual`: a person's Start or Stop pauses Auto for the plug-in session (`action`, and `scope`: the plug-in
  the car is in, or the next one for a Stop given with no car).
* `span_pause`: a pause a person picked for a span (next period, until tomorrow, until resumed). One pause is
  stored at a time, so `manual` and `span_pause` are never both set.
* `held`/`overridden`: the hold of a charge that began by itself outside a window (`window_hold.py`), and a
  person's override of it.
* `car_ended`: the car ended a charge by itself in this plug-in (R3), a person's or the plan's: when, its level then
  when one was read (not an estimate), which car was read, and what the plan waits for after the car ended its
  charge short of the target (`CarEnded`).
* `balancing_paused`/`paused_origin`: load balancing holds a charge back, and whose it was.
* `held_for_safety`/`safety_stopped_at`: the hold was a safety stop (not the below-floor pause): resumed no
  sooner than its gap. `safety_stops`: the safety stops of this plug-in so far; each one after the first doubles the
  gap (`ownership.safety_resume_gap_s`).
* `hold_stop_*`: the stops sent under a person's Stop of a charge the charger began by itself (C7, R5): when
  they went out, when the last was tried, whether SpotNav gave up, and whether one is on its way.
* `guest_met`: a guest car's amount is delivered at this plug-in (`events.GuestMet`): nothing automatic starts the
  charger again until the unplug, and a charge the charger begins by itself is held; a person's Start or a
  Charge-now start still charges.
* `spotnav_resumed`: load balancing gave back a charge nobody here owns (the charger's own) with a start of
  SpotNav's: the hold leaves it alone, as a charge SpotNav started, until it is seen off or stopped (today's
  `WindowHold.owned` from that start on). Its owner stays nobody's.
* `pending`: the commands the core asked for whose results have not come back yet (`ownership.CommandResult`).

Serialised as JSON with a version field (`to_dict`/`from_dict`); a record of another version is refused. The
record a charger keeps across restarts (`to_store`/`from_store`) leaves out what a restart clears anyway
(`TRANSIENT_FIELDS`: commands awaiting a result, the stops under a person's Stop, the safety stop's gap).

Version 2 keeps the whole car-ended record (`car_ended`) where version 1 kept only its instant (`car_ended_at`). A
version 1 record is still read (`from_dict`, `from_store`): its car-ended record has that instant and nothing else
known (no level, no car, no wait). Only version 2 is written (read by every release from 2.1 on); a build that knows
only version 1 refuses it and reads the ownership keys instead, which 3.0 no longer writes, so it reads nobody's charge.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timedelta
import json
from typing import Any, Final

#: The version of the serialised record (`to_dict`).
SESSION_VERSION: Final = 2
#: The version of the stored record (`to_store`): a stored record of any other version is read as none.
STORED_VERSION: Final = 2
#: The earlier versions still read (`from_dict`, `from_store`): version 1 kept only when the car ended a charge.
READ_VERSIONS: Final = (1, 2)
#: What a restart clears (`ownership._restart`), so never stored: commands awaiting a result, the stops under a
#: person's Stop and their give-up, and the safety stop's gap.
TRANSIENT_FIELDS: Final = (
    "pending",
    "hold_stop_times",
    "hold_tried_at",
    "hold_gave_up",
    "hold_stop_pending",
    "held_for_safety",
    "safety_stopped_at",
    "safety_stops",
    "spotnav_resumed",
)
#: Fields a serialised record written before they were kept may lack (an older debug bundle): read as their default.
LATER_FIELDS: Final = frozenset({"spotnav_resumed", "guest_met", "safety_stops"})
#: Fields the stored record carries only when they are not their default (`to_store`), so a record without a guest
#: is the one an older build reads.
STORED_WHEN_SET: Final = frozenset({"guest_met"})

OWNER_NONE: Final = "none"
OWNER_PLAN: Final = "plan"
OWNER_SOLAR: Final = "solar"
OWNER_PERSON: Final = "person"
OWNER_CHARGER_SELF: Final = "charger_self"
OWNER_TOP_OFF: Final = "top_off"
OWNER_CHARGE_NOW: Final = "charge_now"
#: The car's known state of charge is below its minimum charge level: SpotNav charges it at once, at full current.
OWNER_MIN_SOC: Final = "min_soc"
#: A charge to the car's own limit that the car ended by itself: the charger is left on, not stopped, so the car can
#: draw for its own needs (preconditioning, cell balancing). Memory only (`ChargeSession.to_store`).
OWNER_LEFT_ON: Final = "left_on"
#: The charger rests in its own solar mode in place of a stop (a zappi that has learnt to rest in Eco+,
#: `StartStopPath.rests`): its charge control reads on, it draws the surplus only, and whatever it then charges is
#: nobody's to hold, claim or stop. Reached by a stop the shell carried out as a rest (`CommandResult.rested`) or by a
#: report of the control in that mode (`ChargerReportedOn.rest_mode`). No charge SpotNav started. Memory only
#: (`ChargeSession.to_store`): after a restart the mode itself says so again.
OWNER_RESTING: Final = "resting"
OWNERS: Final = (
    OWNER_NONE,
    OWNER_PLAN,
    OWNER_SOLAR,
    OWNER_PERSON,
    OWNER_CHARGER_SELF,
    OWNER_TOP_OFF,
    OWNER_CHARGE_NOW,
    OWNER_MIN_SOC,
    OWNER_LEFT_ON,
    OWNER_RESTING,
)
#: Owners whose charge SpotNav started (the hold leaves such a charge alone).
SPOTNAV_OWNERS: Final = frozenset(
    {OWNER_PLAN, OWNER_SOLAR, OWNER_PERSON, OWNER_TOP_OFF, OWNER_CHARGE_NOW, OWNER_MIN_SOC, OWNER_LEFT_ON}
)
#: Owners kept in memory only: the stored record names nobody's charge in their place (`to_store`).
MEMORY_ONLY_OWNERS: Final = frozenset({OWNER_LEFT_ON, OWNER_RESTING})

MANUAL_START: Final = "start"
MANUAL_STOP: Final = "stop"
MANUAL_ACTIONS: Final = (MANUAL_START, MANUAL_STOP)
SCOPE_PLUG_IN: Final = "plug_in"
SCOPE_NEXT_PLUG_IN: Final = "next_plug_in"
MANUAL_SCOPES: Final = (SCOPE_PLUG_IN, SCOPE_NEXT_PLUG_IN)

SPAN_NEXT_PERIOD: Final = "next_period"
SPAN_UNTIL_TOMORROW: Final = "until_tomorrow"
SPAN_UNTIL_RESUMED: Final = "until_resumed"
SPAN_CHOICES: Final = (SPAN_NEXT_PERIOD, SPAN_UNTIL_TOMORROW, SPAN_UNTIL_RESUMED)


class SessionError(ValueError):
    """A serialised session that cannot be read: another version, or a field of the wrong shape."""


@dataclass(frozen=True)
class ManualPause:
    """A person's Start or Stop pausing Auto for a plug-in session."""

    action: str
    scope: str

    def __post_init__(self) -> None:
        if self.action not in MANUAL_ACTIONS or self.scope not in MANUAL_SCOPES:
            raise SessionError(f"not a manual pause: {self.action!r} {self.scope!r}")


@dataclass(frozen=True)
class PendingCommand:
    """A command the core asked for, awaiting its result: what it was and what the result needs to know."""

    command: str
    reason: str
    owner_before: str = OWNER_NONE
    #: For a start: who owns the charge once it went out.
    owner_after: str | None = None
    #: For a balancing resume: whose charge it gives back (`None`: nobody's).
    paused_origin: str | None = None
    #: For a balancing stop: whether the charge was on; for a re-arm stop: whether it was charging.
    was_on: bool = False
    #: For a balancing stop: `pause` (below the floor) or a safety stop's code.
    code: str | None = None
    #: For a stop: whether it clears the plan too.
    clear_schedule: bool = False
    #: The plug-in it was asked for in ended before its result came back (an unplug, or a plug-in after a known
    #: unplug, decided meanwhile): load balancing holds nothing back for it (today's `_session_generation`).
    earlier_plug_in: bool = False


@dataclass(frozen=True)
class CarEndedWait:
    """What the plan waits for after the car ended its charge short of the target with no level read then that says
    it is full: the plan's target then, the level the car ended at (an estimate from delivered energy, or a reading
    older than the end; `None` when none was known), and whether it was estimated. Serialised in today's
    `car_ended_wait` shape, `{"target", "level", "estimated"}`."""

    target: float
    level: float | None = None
    estimated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"target": self.target, "level": self.level, "estimated": self.estimated}


@dataclass(frozen=True)
class CarEnded:
    """The car ended a charge by itself in this plug-in (R3): when, its level then when one was read (never an
    estimate: only a read level says the car is full), which car was read (`None`: not known), what the plan
    waits for (`None`: nothing), and until when the plan is done for the plug-in (`plan_done_until`, the local midnight
    after the end; `None`: not done): the car stopped taking the plan's own charge after it had drawn (or the charger
    said it finished), not shown full, with no wait for a level and no fresh level read then that showed room.
    Serialised only when set, so every other record keeps the shape an earlier build reads."""

    at: datetime
    soc: float | None = None
    vehicle: str | None = None
    wait: CarEndedWait | None = None
    plan_done_until: datetime | None = None

    @property
    def plan_done(self) -> bool:
        """Whether the record says the plan is done for the plug-in (until `plan_done_until`)."""
        return self.plan_done_until is not None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "at": _iso(self.at),
            "soc": self.soc,
            "vehicle": self.vehicle,
            "wait": None if self.wait is None else self.wait.to_dict(),
        }
        if self.plan_done_until is not None:
            out["plan_done_until"] = _iso(self.plan_done_until)
        return out


@dataclass(frozen=True)
class ChargeSession:
    """One charger's ownership and person intent. Frozen: `ownership.decide` returns a new one."""

    plugged: bool | None = None
    owner: str = OWNER_NONE
    manual: ManualPause | None = None
    span_pause: str | None = None
    held: bool = False
    overridden: bool = False
    car_ended: CarEnded | None = None
    guest_met: bool = False
    balancing_paused: bool = False
    paused_origin: str | None = None
    held_for_safety: bool = False
    safety_stopped_at: datetime | None = None
    safety_stops: int = 0
    hold_stop_times: tuple[datetime, ...] = field(default=())
    hold_tried_at: datetime | None = None
    hold_gave_up: bool = False
    hold_stop_pending: bool = False
    spotnav_resumed: bool = False
    pending: tuple[PendingCommand, ...] = field(default=())

    def __post_init__(self) -> None:
        if self.owner not in OWNERS:
            raise SessionError(f"not an owner: {self.owner!r}")
        if self.span_pause is not None and self.span_pause not in SPAN_CHOICES:
            raise SessionError(f"not a pause choice: {self.span_pause!r}")
        if self.manual is not None and self.span_pause is not None:
            raise SessionError("one pause at a time: a manual pause and a span pause")
        if self.paused_origin is not None and self.paused_origin not in OWNERS:
            raise SessionError(f"not an owner: {self.paused_origin!r}")

    # ------------------------------------------------------------------ queries

    @property
    def paused(self) -> bool:
        """Whether a pause holds Auto's execution (a person's Start or Stop, or a span they picked)."""
        return self.manual is not None or self.span_pause is not None

    @property
    def held_off_by_person(self) -> bool:
        """Whether a person's Stop pauses Auto: any charge the charger begins is stopped (C7)."""
        return self.manual is not None and self.manual.action == MANUAL_STOP

    @property
    def start_pending(self) -> bool:
        """Whether a start the core asked for has not come back: the charge that runs is that start's."""
        return any(command.command == "start" for command in self.pending)

    @property
    def car_ended_at(self) -> datetime | None:
        """When the car ended a charge by itself in this plug-in (`car_ended`), or `None`."""
        return None if self.car_ended is None else self.car_ended.at

    @property
    def person_started(self) -> bool:
        """Whether a person's Start pauses Auto: nothing automatic stops their charge."""
        return self.manual is not None and self.manual.action == MANUAL_START

    def with_changes(self, **changes: Any) -> ChargeSession:
        return replace(self, **changes)

    # ------------------------------------------------------------------ serialisation

    def to_dict(self) -> dict[str, Any]:
        """Plain JSON values, with the version. Every field is written, so a reader needs no defaults."""
        return {
            "version": SESSION_VERSION,
            "plugged": self.plugged,
            "owner": self.owner,
            "manual": None
            if self.manual is None
            else {"action": self.manual.action, "scope": self.manual.scope},
            "span_pause": self.span_pause,
            "held": self.held,
            "overridden": self.overridden,
            "car_ended": None if self.car_ended is None else self.car_ended.to_dict(),
            "guest_met": self.guest_met,
            "balancing_paused": self.balancing_paused,
            "paused_origin": self.paused_origin,
            "held_for_safety": self.held_for_safety,
            "safety_stopped_at": _iso(self.safety_stopped_at),
            "safety_stops": self.safety_stops,
            "hold_stop_times": [_iso(moment) for moment in self.hold_stop_times],
            "hold_tried_at": _iso(self.hold_tried_at),
            "hold_gave_up": self.hold_gave_up,
            "hold_stop_pending": self.hold_stop_pending,
            "spotnav_resumed": self.spotnav_resumed,
            "pending": [
                {
                    "command": command.command,
                    "reason": command.reason,
                    "owner_before": command.owner_before,
                    "owner_after": command.owner_after,
                    "paused_origin": command.paused_origin,
                    "was_on": command.was_on,
                    "code": command.code,
                    "clear_schedule": command.clear_schedule,
                    "earlier_plug_in": command.earlier_plug_in,
                }
                for command in self.pending
            ],
        }

    @classmethod
    def from_dict(cls, raw: Any) -> ChargeSession:
        """A session from `to_dict`'s output, or `SessionError`: every field checked, none coerced."""
        raw = upgraded(raw)
        expected = {"version"} | {item.name for item in fields(cls)}
        if not expected - LATER_FIELDS <= set(raw) <= expected:
            raise SessionError(f"session fields differ: {sorted((set(raw) ^ expected) - (LATER_FIELDS - set(raw)))}")
        manual = raw["manual"]
        try:
            return cls(
                plugged=_optional_bool(raw["plugged"], "plugged"),
                owner=_text(raw["owner"], "owner"),
                manual=None
                if manual is None
                else ManualPause(_text(_member(manual, "action"), "action"), _text(_member(manual, "scope"), "scope")),
                span_pause=_optional_text(raw["span_pause"], "span_pause"),
                held=_bool(raw["held"], "held"),
                overridden=_bool(raw["overridden"], "overridden"),
                car_ended=_car_ended(raw["car_ended"]),
                guest_met=_bool(raw.get("guest_met", False), "guest_met"),
                balancing_paused=_bool(raw["balancing_paused"], "balancing_paused"),
                paused_origin=_optional_text(raw["paused_origin"], "paused_origin"),
                held_for_safety=_bool(raw["held_for_safety"], "held_for_safety"),
                safety_stopped_at=_instant(raw["safety_stopped_at"], "safety_stopped_at"),
                safety_stops=_count(raw.get("safety_stops", 0), "safety_stops"),
                hold_stop_times=tuple(_required_instant(value, "hold_stop_times") for value in _list(raw["hold_stop_times"])),
                hold_tried_at=_instant(raw["hold_tried_at"], "hold_tried_at"),
                hold_gave_up=_bool(raw["hold_gave_up"], "hold_gave_up"),
                hold_stop_pending=_bool(raw["hold_stop_pending"], "hold_stop_pending"),
                spotnav_resumed=_bool(raw.get("spotnav_resumed", False), "spotnav_resumed"),
                pending=tuple(
                    PendingCommand(
                        command=_text(_member(pending, "command"), "command"),
                        reason=_text(_member(pending, "reason"), "reason"),
                        owner_before=_text(_member(pending, "owner_before"), "owner_before"),
                        owner_after=_optional_text(_member(pending, "owner_after"), "owner_after"),
                        paused_origin=_optional_text(_member(pending, "paused_origin"), "paused_origin"),
                        was_on=_bool(_member(pending, "was_on"), "was_on"),
                        code=_optional_text(_member(pending, "code"), "code"),
                        clear_schedule=_bool(_member(pending, "clear_schedule"), "clear_schedule"),
                        # Absent in a record written before it was kept (an older debug bundle): this plug-in.
                        earlier_plug_in=_bool(pending.get("earlier_plug_in", False), "earlier_plug_in"),
                    )
                    for pending in _list(raw["pending"])
                ),
            )
        except SessionError:
            raise
        except (TypeError, ValueError) as err:
            raise SessionError(str(err)) from err

    def stored(self) -> ChargeSession:
        """This session as a restart reads it back: the transient fields at their defaults, and an owner kept in memory
        only as nobody's (`to_store`)."""
        return replace(self, **{name: _DEFAULTS[name] for name in TRANSIENT_FIELDS})._memory_dropped()

    def _memory_dropped(self) -> ChargeSession:
        """This session with an owner kept in memory only (`MEMORY_ONLY_OWNERS`) as nobody's, and a balancing pause of
        such a charge as none."""
        session = self
        if session.owner in MEMORY_ONLY_OWNERS:
            session = replace(session, owner=OWNER_NONE)
        if session.paused_origin in MEMORY_ONLY_OWNERS:
            session = replace(session, balancing_paused=False, paused_origin=None)
        return session

    def to_store(self) -> dict[str, Any]:
        """The record a charger keeps across restarts: `to_dict` without the transient fields, with its own
        version (`STORED_VERSION`). An owner kept in memory only (`MEMORY_ONLY_OWNERS`) is stored as nobody's, and a
        balancing pause of such a charge as none: a restart forgets it, and an earlier build reads the record."""
        record = {
            key: value
            for key, value in self._memory_dropped().to_dict().items()
            if key not in TRANSIENT_FIELDS and not (key in STORED_WHEN_SET and value == _STORED_DEFAULTS[key])
        }
        record["version"] = STORED_VERSION
        return record

    @classmethod
    def from_store(cls, raw: Any) -> ChargeSession:
        """A session from `to_store`'s output (the transient fields at their defaults), or `SessionError`: another
        version, a missing field, or a field of the wrong shape. A field this release does not know is a later
        release's of the same version (3.0 keeps version 2): read past, so going back to this release still reads
        who owns the charge (3.0 no longer writes the ownership keys a refused record would be read from). The
        record is written whole at every save, so it is not kept."""
        if not isinstance(raw, dict):
            raise SessionError("a stored session is an object")
        if raw.get("version") not in READ_VERSIONS or isinstance(raw.get("version"), bool):
            raise SessionError(f"stored session version {raw.get('version')!r} is not one of {READ_VERSIONS}")
        raw = upgraded(raw)
        expected = {"version"} | {item.name for item in fields(cls) if item.name not in TRANSIENT_FIELDS}
        if not expected - STORED_WHEN_SET <= set(raw):
            raise SessionError(f"stored session fields differ: {sorted(expected - STORED_WHEN_SET - set(raw))}")
        raw = {key: value for key, value in raw.items() if key in expected}
        car_ended = raw.get("car_ended")
        if isinstance(car_ended, dict):
            # Likewise in the car-ended record and its wait.
            bound = _stored_bound(car_ended)
            car_ended = {key: value for key, value in car_ended.items() if key in _CAR_ENDED_KEYS}
            if bound is not None:
                car_ended["plan_done_until"] = bound
            if isinstance(car_ended.get("wait"), dict):
                car_ended["wait"] = {key: value for key, value in car_ended["wait"].items() if key in _WAIT_KEYS}
            raw["car_ended"] = car_ended
        full = ChargeSession().to_dict()
        full.update({key: value for key, value in raw.items() if key != "version"})
        full["version"] = SESSION_VERSION
        return cls.from_dict(full)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> ChargeSession:
        try:
            raw = json.loads(text)
        except ValueError as err:
            raise SessionError("not JSON") from err
        return cls.from_dict(raw)


def upgraded(raw: Any) -> dict[str, Any]:
    """A serialised session (`to_dict`'s, or `to_store`'s) in the current version's shape, or `SessionError`: version
    1's `car_ended_at` becomes a car-ended record with only that instant known. Nothing else is checked here."""
    if not isinstance(raw, dict):
        raise SessionError("a session is an object")
    version = raw.get("version")
    if isinstance(version, bool) or version not in READ_VERSIONS:
        raise SessionError(f"session version {version!r} is not one of {READ_VERSIONS}")
    if version == SESSION_VERSION:
        return raw
    upgraded_raw = {key: value for key, value in raw.items() if key != "car_ended_at"}
    if "car_ended_at" not in raw:
        raise SessionError("missing 'car_ended_at'")
    at = raw["car_ended_at"]
    upgraded_raw["car_ended"] = None if at is None else {"at": at, "soc": None, "vehicle": None, "wait": None}
    upgraded_raw["version"] = SESSION_VERSION
    return upgraded_raw


#: The bound is the local midnight after the end: at most a day of 25 hours later.
_MAX_PLAN_DONE: Final = timedelta(hours=25)


def _stored_bound(raw: dict[str, Any]) -> str | None:
    """A stored record's `plan_done_until`, or `None` when it is missing, unreadable or no midnight after the end: it
    only holds a charge back, so a bad one is dropped alone, never with the record of who owns the charge."""
    try:
        bound = _instant(raw.get("plan_done_until"), "car_ended.plan_done_until")
        at = _required_instant(raw.get("at"), "car_ended.at")
    except SessionError:
        return None
    if bound is None or not at < bound <= at + _MAX_PLAN_DONE:
        return None
    return str(raw["plan_done_until"])


_CAR_ENDED_KEYS: Final = frozenset({"at", "soc", "vehicle", "wait"})
#: Written only when set. `plan_done` is the unbounded flag of a build before 3.0.0b9: read and dropped (a plan done
#: with no bound holds no window).
_CAR_ENDED_OPTIONAL_KEYS: Final = frozenset({"plan_done", "plan_done_until"})
_WAIT_KEYS: Final = frozenset({"target", "level", "estimated"})


def _car_ended(raw: Any) -> CarEnded | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - _CAR_ENDED_OPTIONAL_KEYS != _CAR_ENDED_KEYS:
        raise SessionError("car_ended is not a car-ended record")
    wait = raw["wait"]
    if wait is not None:
        if not isinstance(wait, dict) or set(wait) != _WAIT_KEYS:
            raise SessionError("car_ended.wait is not a wait")
        wait = CarEndedWait(
            target=_number(wait["target"], "car_ended.wait.target"),
            level=_optional_number(wait["level"], "car_ended.wait.level"),
            estimated=_bool(wait["estimated"], "car_ended.wait.estimated"),
        )
    return CarEnded(
        at=_required_instant(raw["at"], "car_ended.at"),
        soc=_optional_number(raw["soc"], "car_ended.soc"),
        vehicle=_optional_text(raw["vehicle"], "car_ended.vehicle"),
        wait=wait,
        plan_done_until=_instant(raw.get("plan_done_until"), "car_ended.plan_done_until"),
    )


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise SessionError(f"{what} is not a number")
    return float(value)


def _optional_number(value: Any, what: str) -> float | None:
    return None if value is None else _number(value, what)


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _member(raw: Any, key: str) -> Any:
    if not isinstance(raw, dict) or key not in raw:
        raise SessionError(f"missing {key!r}")
    return raw[key]


def _count(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SessionError(f"{what} is not a count")
    return value


def _bool(value: Any, what: str) -> bool:
    if not isinstance(value, bool):
        raise SessionError(f"{what} is not a boolean")
    return value


def _optional_bool(value: Any, what: str) -> bool | None:
    return None if value is None else _bool(value, what)


def _text(value: Any, what: str) -> str:
    if not isinstance(value, str):
        raise SessionError(f"{what} is not text")
    return value


def _optional_text(value: Any, what: str) -> str | None:
    return None if value is None else _text(value, what)


def _list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise SessionError("not a list")
    return value


def _instant(value: Any, what: str) -> datetime | None:
    if value is None:
        return None
    return _required_instant(value, what)


def _required_instant(value: Any, what: str) -> datetime:
    if not isinstance(value, str):
        raise SessionError(f"{what} is not an instant")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as err:
        raise SessionError(f"{what} is not an instant") from err
    if moment.tzinfo is None:
        raise SessionError(f"{what} must be timezone-aware")
    return moment


_DEFAULTS: Final[dict[str, Any]] = {name: getattr(ChargeSession(), name) for name in TRANSIENT_FIELDS}
_STORED_DEFAULTS: Final[dict[str, Any]] = {name: getattr(ChargeSession(), name) for name in STORED_WHEN_SET}
