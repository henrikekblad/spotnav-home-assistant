"""Who owns a charger's charge and which person intent holds: one pure, total, deterministic decision.

`decide(session, event, now) -> (session, commands)`. No Home Assistant imports, no clock of its own (`now` is
passed), no I/O. Commands are intents for a shell to carry out (`Start(reason)`, `Stop(reason)`, `Keep()`,
`Notify(code)`); what became of one comes back as a `CommandResult` event, and only then does the owner change
(a start that never went out owns nothing, a stop that never went out keeps the owner: findings I4 and S-a).

The rules are today's, as the manual-pause specs and their three review rounds settled them
(plans/ha_manual_override_and_fixes.md, ha_override_review_fixes*.md), encoded once:

* The gate every automatic decision asks (`automatic_allowed`): a pause holds Auto's starts, claims and
  balancing resumes; a stop still may, except of a person's Start (A). Under a person's Start, load balancing
  resumes their charge; a charge a person started is resumed under any pause but their Stop (C5, R4).
* A person's Start or Stop pauses Auto for the plug-in session (`ManualPause`): a Stop with no car plugged in is
  for the next plug-in, which a first definite connection after a restart starts (C1, C2); the pause ends at
  the unplug (or a plug-in that shows the session ended unseen), at Resume or Follow, at another pause choice,
  and for a Start when the car ends the charge by itself (R3, C8). A span pause the person chose is kept.
* A person's Resume ends their Start too (2.5.1): the charge it ran is the plan's from then on, so the plan's re-arm or
  install keeps it inside an open window and stops it outside every window, as its own. Follow ends the pause only.
* Under a person's Stop a charge the charger begins by itself is stopped at once (C7), at most once per
  `PERSON_HOLD_STOP_GAP_S`, and after `PERSON_HOLD_MAX_STOPS` stops in `PERSON_HOLD_WINDOW_S` SpotNav gives up
  and says so (`charger_ignores_stop`, R5).
* After the car ended a charge (a person's, or the plan's), a car known full skips every later window of the plug-in
  unless its need grew; a plan that waits for the car's level skips every window until a level read since says the
  car is below the target; otherwise only the window open then is skipped (R3). The session keeps the whole record
  (`car_ended`: when, the level read then, which car, what the plan waits for); what the rule reads besides it comes
  as the event's car facts (`CarFacts`), read right before the decision.
* A window that opens (its timer, a re-arm) while the charger says no car is plugged in starts nothing: the plug-in
  inside it does. A charger that says nothing at that moment (offline, its status unavailable) counts as what it
  last said (`car_away`): after an unplug, nothing starts either. A charger that cannot say is started as before.
* A re-arm inside an open window (a restart, a follow, an install) while load balancing holds a charge back starts
  nothing and keeps that memory: the regulator gives the charge back when there is room, as without the re-arm.
* The hold of a charge that began by itself outside a window, its override, the claim of one inside a window
  as the plan's, the stop of a plan charge that strays, the re-arm's stop outside the windows, the window ends,
  the top-off, the target and need-met stops, the sun's start, stop and take-over (I4), load balancing's pause,
  resume and the charge it drops: as `execution/controller/` and `execution/auto_execution.py` decide them today, including the
  places the research found questionable (left as they are in step 1, see docs/architecture-state.md).
* A window's end stops only the plan's own charge (`window_end_spared`): a person's Start, a Charge-now start
  and the sun's charge go on, and so does one load balancing holds back for them; the last window's end then
  ends the plan with no stop and no top-off (I3, decided in today's code and here together).
* The car's minimum charge level (`min_soc_start`, `min_soc_end`): below it SpotNav charges at once as an owner of its
  own, through any plan, window or sun, but never through a pause a person chose or their Stop, and never takes a
  person's own charge. A window's end, a re-arm, the hold, the sun's stop and a strategy change leave it alone. At
  the floor a plan window open now or the sun takes it over with no command, or it is stopped once.
* A guest car's amount delivered (`GuestMet`, `guest_met`): the charge is stopped unless a person's Start or a
  Charge-now start runs it, and until the unplug nothing automatic starts the charger (no window, no sun, no claim,
  no balancing resume of such a charge); a charge the charger begins by itself is held as one outside the windows
  (and a person's override of that hold, as there, lets it go on). A person's Start and Charge now still charge.
  A plug-in after a known unplug, the unplug, or the guest plan ending (`met` false) clears it; a restart keeps it.
* A settings change whose answer is to wait supersedes the plan (`plan_superseded`): the plan's own charge is stopped
  and the plan cleared, as a need met does; a charge the plan does not own (a person's Start, a Charge-now start, the
  car's minimum level, the sun's, a top-off) goes on.
* A strategy change hands a running charge over instead of stopping it: to `solar`, the plan's charge goes to the
  sun when the sun's rules keep it (`sun_keeps`), else it is stopped once. The other way, a plan window that opens
  while the sun runs a charge takes it over at its start, with no command.
* A plan that charges to the car's own limit and ends with the car drawing nothing by itself (`LeaveOn`: the last
  window's end, a top-off the car ended, the car ending it full inside a window) leaves the charge on instead of
  stopping it (`left_on`), so the car can draw for its own needs (preconditioning, cell balancing). Only the plan's own
  charge or its top-off, never under a pause. Nothing stops it that spares a person's charge: a window's end, the
  re-arm, the hold (it is SpotNav's), the sun's stop or take-over. The next plan's window takes it over as the plan's,
  a person's Stop, the charger seen off or the unplug end it, load balancing pauses and resumes it as any, and a
  restart forgets it (`session.MEMORY_ONLY_OWNERS`). The unplug (also one seen only as a new plug-in) stops the charger
  once (`REASON_LEFT_ON`, decided again by its task, `RECHECK_LEFT_ON`), as the plan's end would have: left on, the
  next car would charge at any price, since nothing turns the charger on for the hold to see.
* A charger that has learnt to rest (its stop ends a session of its own that no command begins again, a zappi whose
  operator authorises each session) is not stopped: the shell carries a stop out as a rest in the charger's own solar
  mode and says so in the stop's result (`CommandResult.rested`), and the charger is at rest (`resting`). Its charge
  control reads on with nothing running that anybody asked for, and what it charges there is the surplus: a report of
  the control in that mode (`ChargerReportedOn.rest_mode`) decides nothing, so no hold, no claim, no stray charge's
  stop and no stop under a person's Stop. A plan window's start, a person's Start and the sun's start take it out of
  the rest as they take a charger that is off. A control that leaves the rest by nobody here (a mode chosen at the
  charger) is a charge that began by itself, as after a control that was off. It is no charge SpotNav started, and
  a restart forgets it (`session.MEMORY_ONLY_OWNERS`): the mode says so again at the first report. Only load
  balancing's stop for an overload selects the charger's stop there, and that stop is held back as nobody's charge
  is: nothing else may bring the charger's own mode back, where it may draw its whole current (its boost, a share
  from the grid). The regulator's resume gives it back as the rest it was (`CommandResult.rested`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import ClassVar, Final

from .clock import stamp_after_step_back
from .events import (
    BalancingDropped,
    BalancingPause,
    BalancingResume,
    CAR_FACTS,
    CarEnded,
    CarLevelRead,
    CarLimitRaised,
    ChargerReportedOff,
    ChargerReportedOn,
    ChargerReportedUnreadable,
    CommandResult,
    ConnectionUnknown,
    DirectStart,
    DirectStop,
    Event,
    FinalWindowEnd,
    HAND_TO_PLAN,
    HAND_TO_SOLAR,
    GuestMet,
    LeaveOn,
    MinSocEnd,
    MinSocStart,
    NeedMet,
    PauseChoiceMade,
    PersonStart,
    PersonStop,
    PlanDropped,
    PlanInstalled,
    PlanSuperseded,
    PlugIn,
    Rearm,
    Recheck,
    RECHECK_CLAIM,
    RECHECK_HOLD,
    RECHECK_LEFT_ON,
    RECHECK_PERSON_HOLD,
    RECHECK_STRAY,
    Restart,
    Resume,
    RESUME_EXPIRED,
    RESUME_FOLLOW,
    SolarStart,
    SolarStop,
    StrategyChange,
    TargetReached,
    Timer,
    TopOffEnd,
    TRIGGER_PLUG_IN,
    TRIGGER_REARM,
    TRIGGER_RETRY,
    Unplug,
    WindowEnd,
    WindowStart,
)
from .session import (
    CarEnded as EndedRecord,
    CarEndedWait,
    ChargeSession,
    ManualPause,
    MANUAL_START,
    MANUAL_STOP,
    OWNER_CHARGE_NOW,
    OWNER_CHARGER_SELF,
    OWNER_LEFT_ON,
    OWNER_RESTING,
    OWNER_MIN_SOC,
    OWNER_NONE,
    OWNER_PERSON,
    OWNER_PLAN,
    OWNER_SOLAR,
    OWNER_TOP_OFF,
    PendingCommand,
    SCOPE_NEXT_PLUG_IN,
    SCOPE_PLUG_IN,
    SPOTNAV_OWNERS,
)

#: The gate's kinds (`controller.AUTOMATIC_*`).
GATE_START: Final = "start"
GATE_STOP: Final = "stop"
GATE_BALANCING_RESUME: Final = "balancing_resume"
GATE_PERSON_RESUME: Final = "person_resume"

#: Under a person's Stop (C7), a charge the charger begins by itself is stopped at most once per
#: `PERSON_HOLD_STOP_GAP_S` seconds, and at most `PERSON_HOLD_MAX_STOPS` times in any `PERSON_HOLD_WINDOW_S` of the
#: plug-in (every stop sent counts, taken or not): then SpotNav gives up and says so
#: (`ChargingController.ignores_person_stop`) rather than cycle the charger or send a stop per report. The controller
#: (`execution/controller/`) imports these to time and log the same stops.
PERSON_HOLD_STOP_GAP_S: Final = 30.0
PERSON_HOLD_MAX_STOPS: Final = 3
PERSON_HOLD_WINDOW_S: Final = 600.0
#: A charge load balancing stopped for safety (not its below-floor pause) is held back for the regulator's resume when
#: it was a person's, the plan's or a top-off's (2.5.7: before, only a person's, and a plan's charge stopped for the
#: fuse waited for the next window however much room came back), or one left on after the car ended it full (its
#: top-off's successor). A charge the charger began by itself while a person's Start stood is held as that person's
#: (`_persons_own_charge`). Another owner's is not held, as before.
SAFETY_STOP_HELD: Final = frozenset({OWNER_PERSON, OWNER_PLAN, OWNER_TOP_OFF, OWNER_LEFT_ON})
#: Such a charge is resumed by the regulator no sooner than this many seconds after the last such stop (and then only
#: with its margin and dwell, within its resume limit), so a fuse that keeps needing the stop never cycles it. Each
#: further safety stop in the same plug-in doubles the gap, up to `SAFETY_RESUME_GAP_MAX_S` (`safety_resume_gap_s`):
#: the gap alone keeps resumes more than ten minutes apart, so the resume limit's back-off never comes for them.
SAFETY_RESUME_GAP_S: Final = 300.0
SAFETY_RESUME_GAP_MAX_S: Final = 1800.0
#: How far the car's level must have dropped since it ended a charge for its need to have grown: the hysteresis the
#: sun's rules use (`execution/solar_execution.SOC_DROP_PCT`, which is this one).
SOC_DROP_PCT: Final = 2.0

#: The notification code when SpotNav gives up stopping a charger under a person's Stop.
NOTIFY_CHARGER_IGNORES_STOP: Final = "charger_ignores_stop"

#: Command reasons.
REASON_PLAN_WINDOW: Final = "plan_window"
REASON_CLAIM: Final = "claim"
REASON_PERSON: Final = "person"
REASON_DIRECT: Final = "direct"
REASON_SOLAR: Final = "solar"
REASON_TAKE_OVER: Final = "take_over"
REASON_BALANCING: Final = "balancing"
REASON_BALANCING_RESUME: Final = "balancing_resume"
REASON_WINDOW_END: Final = "window_end"
REASON_FINAL_WINDOW_END: Final = "final_window_end"
REASON_REARM: Final = "rearm"
REASON_STRAY: Final = "stray"
REASON_HOLD: Final = "hold"
REASON_PERSON_HOLD: Final = "person_hold"
REASON_PAUSE: Final = "pause"
REASON_STRATEGY: Final = "strategy"
REASON_TARGET: Final = "target"
REASON_NEED_MET: Final = "need_met"
#: A settings change answered by a wait superseded the plan: its own charge is stopped and the plan cleared
#: (`PlanSuperseded`).
REASON_SUPERSEDED: Final = "superseded"
REASON_TOP_OFF_END: Final = "top_off_end"
REASON_MIN_SOC: Final = "min_soc"
#: A guest car's amount is delivered: its charge is stopped and the plan cleared (`GuestMet`).
REASON_GUEST_MET: Final = "guest_met"
#: A charge left on for a car (`LeaveOn`) whose car was unplugged, or may have been: the charger is stopped once, as the
#: plan's end would have stopped it, so the next car's charge is decided afresh (`RECHECK_LEFT_ON`).
REASON_LEFT_ON: Final = RECHECK_LEFT_ON

#: Who owns a charge a start of this reason began, when no pending command says (a result that came back after
#: a later command replaced the pending one).
_START_OWNER: Final = {
    REASON_PLAN_WINDOW: OWNER_PLAN,
    REASON_CLAIM: OWNER_PLAN,
    REASON_PERSON: OWNER_PERSON,
    REASON_SOLAR: OWNER_SOLAR,
    REASON_MIN_SOC: OWNER_MIN_SOC,
}

#: Who owns a charge a plan window's end leaves running: a person, a Charge-now start, the sun, the car's minimum
#: charge level and a charge left on after the car ended it full (`LeaveOn`). Never the plan, its top-off, or a charge
#: the charger began by itself.
WINDOW_END_SPARED: Final = frozenset({OWNER_PERSON, OWNER_CHARGE_NOW, OWNER_SOLAR, OWNER_MIN_SOC, OWNER_LEFT_ON})
#: Who owns a charge a plan window open now claims as the plan's, with no command (the claim): nobody, the charger by
#: itself, or a charge left on after the car ended it full (the next plan's window takes it over).
CLAIMABLE: Final = frozenset({OWNER_NONE, OWNER_CHARGER_SELF, OWNER_LEFT_ON})
#: A charge started by hand (a person's Start, a Charge-now start) that a plan window's start never takes over as the
#: plan's: it keeps its owner and nothing is sent. Normally a person's intent holds the window back already; this
#: covers a restart that read the owner but not the intent (a crash between the Start's own save and the settings
#: store's pause, step 8), where taking it over would make the window's end stop it.
WINDOW_START_SPARED: Final = frozenset({OWNER_PERSON, OWNER_CHARGE_NOW})

#: Today's `charge_origin` values, as owners (`None`: nobody's).
#: The start that releases the hold of a self-started charge when Auto's wait for prices ends with no plan: the charge
#: is nobody's again, as it was before the hold (a plan installed later stops it outside its windows, as any).
CAUSE_PRICE_WAIT_RELEASE: Final = "price_wait_release"
ORIGIN_OWNER: Final = {
    CAUSE_PRICE_WAIT_RELEASE: OWNER_NONE,
    "manual": OWNER_PERSON,
    "solar": OWNER_SOLAR,
    "plan_window": OWNER_PLAN,
    "other": OWNER_CHARGE_NOW,
    "min_soc": OWNER_MIN_SOC,
}


@dataclass(frozen=True)
class Command:
    """An intent for the shell."""

    kind: ClassVar[str] = "command"

    def to_dict(self) -> dict[str, str]:
        record = {"kind": self.kind}
        record.update({key: value for key, value in self.__dict__.items() if isinstance(value, str)})
        return record


@dataclass(frozen=True)
class Start(Command):
    kind: ClassVar[str] = "start"
    reason: str


@dataclass(frozen=True)
class Stop(Command):
    kind: ClassVar[str] = "stop"
    reason: str
    clear_schedule: bool = False


@dataclass(frozen=True)
class Keep(Command):
    kind: ClassVar[str] = "keep"


@dataclass(frozen=True)
class Notify(Command):
    kind: ClassVar[str] = "notify"
    code: str


KEEP: Final = Keep()

Decision = tuple[ChargeSession, tuple[Command, ...]]


# ---------------------------------------------------------------------------------------------- the queries


def automatic_allowed(session: ChargeSession, kind: str) -> bool:
    """Whether an automatic decision of this kind may act now (`AutoExecutor.automatic_allowed`)."""
    manual = session.manual
    if kind == GATE_PERSON_RESUME:
        return not (manual is not None and manual.action == MANUAL_STOP)
    if kind == GATE_START and session.guest_met:
        # A guest car's amount is delivered: nothing automatic starts the charger until the unplug.
        return False
    if not session.paused:
        return True
    if manual is not None:
        # The person owns the charger for the plug-in session: a stop agrees with their Stop and never overrules
        # their Start; load balancing resumes only a charge they started.
        if kind == GATE_BALANCING_RESUME:
            return manual.action == MANUAL_START
        return kind == GATE_STOP and manual.action == MANUAL_STOP
    return kind == GATE_STOP


def hold_blocked(session: ChargeSession, *, solar_holds: bool, plan_auto_owned: bool) -> bool:
    """Whether something else owns the charger, so nothing is held: a pause (for an Auto plan), or the sun."""
    return (plan_auto_owned and session.paused) or solar_holds


@dataclass(frozen=True)
class CarFacts:
    """What the car-ended rule (R3) reads besides the session's car-ended record (`events.CAR_FACTS`): the plan's
    target, its car and the level a car read at the end must have reached to be known full for it, and the car's level
    read now, when, and whether it says the car is full for the plan. All unknown by default: only the window open at
    the end is skipped then."""

    plan_target: float | None = None
    plan_vehicle: str | None = None
    plan_full_at: float | None = None
    car_level: float | None = None
    car_level_at: datetime | None = None
    car_level_full: bool = False

    @classmethod
    def of(cls, event: Event) -> CarFacts:
        """The car facts an event carries."""
        return cls(**{name: getattr(event, name) for name in CAR_FACTS})

    def facts(self) -> dict[str, object]:
        """As an event's facts (`events.CAR_FACTS`)."""
        return {name: getattr(self, name) for name in CAR_FACTS}


NO_CAR_FACTS: Final = CarFacts()


def _same_car(record: EndedRecord, plan_vehicle: str | None) -> bool:
    """The record's car is the plan's, or either is not known."""
    return record.vehicle is None or plan_vehicle is None or record.vehicle == plan_vehicle


def car_ended_known_full(record: EndedRecord | None, facts: CarFacts) -> bool:
    """Whether the car that ended a charge was full for the plan in force: its level was read (not estimated) then and
    is at or above the level the plan counts full (`plan_full_at`), for the plan's car."""
    if record is None or record.soc is None or facts.plan_full_at is None:
        return False
    return _same_car(record, facts.plan_vehicle) and record.soc >= facts.plan_full_at


def car_ended_need_grew(record: EndedRecord | None, facts: CarFacts) -> bool:
    """Whether the car's level has dropped by `SOC_DROP_PCT` since it ended a charge at a level read then."""
    if record is None or record.soc is None or facts.car_level is None:
        return False
    return facts.car_level <= record.soc - SOC_DROP_PCT


def car_level_since(record: EndedRecord | None, facts: CarFacts) -> bool:
    """Whether the car's level read now was read after the car ended the charge."""
    if record is None or facts.car_level is None or facts.car_level_at is None:
        return False
    return facts.car_level_at > record.at


def car_ended_waits(record: EndedRecord | None, facts: CarFacts) -> bool:
    """Whether the plan in force is the one the wait for the car's level is for: a wait was kept when the car ended the
    plan's charge, the target is not raised above the one it ended at, and the car is the plan's."""
    if record is None or record.wait is None or facts.plan_target is None:
        return False
    return facts.plan_target <= record.wait.target and _same_car(record, facts.plan_vehicle)


def car_ended_awaits_level(record: EndedRecord | None, facts: CarFacts) -> bool:
    """Whether the plan waits for the car's level after the car ended its charge short of the target: every window
    holds until a level read since says the car is below the target (`car_level_since`, not `car_level_full`)."""
    return car_ended_waits(record, facts) and (not car_level_since(record, facts) or facts.car_level_full)


def car_ended_reads_level(record: EndedRecord | None, facts: CarFacts) -> bool:
    """Whether the car-ended rule reads the car's level now (whether its need grew, or a level read since the end):
    the shell reads the car only then, as today's rule did (a reading may move its estimate's anchor), and after the
    car ended the plan's own charge (`car_ended_done_for_session`)."""
    return (
        car_ended_known_full(record, facts)
        or car_ended_waits(record, facts)
        or (record is not None and record.plan_done)
    )


def car_ended_done_for_session(record: EndedRecord | None, facts: CarFacts, *, at: datetime) -> bool:
    """Whether the car that stopped taking the plan's own charge by itself is done for this plug-in at `at`
    (`plan_done_until`: it had drawn, or the charger said it finished; not shown full, no wait for a level, and no
    fresh level read then that showed room): before the record's bound (the local midnight after the end), while no
    level read since the end shows room (`car_level_since` and not `car_level_full`). Every later window holds then,
    until such a level is read, the bound passes, a plan for another need or departure is installed, the car is
    plugged in again or a person starts it (the last three drop it): a car that ended the charge in one window ends it
    in the next too (27 November: five windows in two hours, each ended by the car within minutes, on a plan with no
    target and a car with no level to read)."""
    if record is None or record.plan_done_until is None or at >= record.plan_done_until:
        return False
    return not (car_level_since(record, facts) and not facts.car_level_full)


def car_ended_holds_window(
    session: ChargeSession, *, open_window_start: datetime | None, facts: CarFacts = NO_CAR_FACTS
) -> bool:
    """R3: after the car ended a charge (a person's, or the plan's), a car known full keeps every later window of the
    plug-in from starting it unless its need grew; after the plan's own charge, so does a car no level read since
    shows room in (`car_ended_done_for_session`); otherwise (a person's charge) only the window already open then is
    skipped.

    A plan that waits for the car's level (`car_ended_awaits_level`: the car ended the plan's charge short of the
    target, its level then an estimate or a reading older than the end, and no level read since says it is below the
    target) keeps every window from starting until one does: a car that took nothing more is not started again on a
    level nobody read. A car known full is decided first (`controller._car_ended_hold` did so)."""
    record = session.car_ended
    if record is None or open_window_start is None:
        return False
    if car_ended_known_full(record, facts):
        return not car_ended_need_grew(record, facts)
    if car_ended_awaits_level(record, facts):
        return True
    if car_ended_done_for_session(record, facts, at=open_window_start):
        return True
    return open_window_start <= record.at


def spotnav_owned(session: ChargeSession) -> bool:
    """Whether the charge is SpotNav's, as the hold of a charge that began by itself outside a window reads it
    (`window_hold.WindowHold.owned`): its owner is one of SpotNav's, or a start of SpotNav's for such an owner awaits
    its result (a report of the charge may come before the start's result does). So is a charge load balancing
    gave back with a start of SpotNav's, also one nobody here owns (`spotnav_resumed`, and its resume awaiting its
    result): SpotNav does not stop a charge it did not stop before."""
    if session.owner in SPOTNAV_OWNERS or session.spotnav_resumed:
        return True
    return any(
        item.command == "start" and (item.owner_after in SPOTNAV_OWNERS or item.reason == REASON_BALANCING_RESUME)
        for item in session.pending
    )


SENT_START: Final = "start"
SENT_STOP: Final = "stop"


def owner_as_sent(session: ChargeSession, sent: str | None) -> str:
    """The owner while a start (`SENT_START`) or a stop (`SENT_STOP`) of ours has gone out and its result is not decided
    yet, as today's code writes `charge_origin` as the command goes out: a start's the owner the start awaiting its
    result is for (the session's own when none awaits one, or it names no owner), a stop's nobody. With nothing sent,
    the session's owner. A save in that gap writes this owner in the record, so a restart
    before the result is decided reads the charge as the command made it (the core end state plan, step 8)."""
    if sent == SENT_STOP:
        return OWNER_NONE
    if sent == SENT_START:
        return next(
            (item.owner_after for item in reversed(session.pending) if item.command == "start" and item.owner_after),
            session.owner,
        )
    return session.owner


def self_started(session: ChargeSession, *, charging: bool, start_pending: bool, stop_recent: bool) -> bool:
    """A charge the charger began by itself: charging, nobody here started it, no start or stop of ours on its
    way, and not a person's override of the hold. A start the core asked for that has not come back is on its way
    too (`session.start_pending`): the shell's own `start_pending` turns false once the charger reports charging,
    while the start's result is still to be fed (a Charge-now start's command still awaited)."""
    return (
        charging
        and not stop_recent
        and session.owner in (OWNER_NONE, OWNER_CHARGER_SELF)
        and not start_pending
        and not session.start_pending
        and not session.overridden
    )


def safety_resume_gap_s(session: ChargeSession) -> float:
    """The gap (seconds) after the last safety stop before load balancing may resume the charge it holds back: 300 s
    after the plug-in's first safety stop, doubled for each one after it (600, 1200), at most 1800 s."""
    doublings = min(max(session.safety_stops - 1, 0), 3)
    return min(SAFETY_RESUME_GAP_S * 2**doublings, SAFETY_RESUME_GAP_MAX_S)


def clock_rebased(session: ChargeSession, now: datetime) -> ChargeSession:
    """The session with each stamp that starts a gap and lies further in the future than that gap taken as stamped
    `now` once the step has settled (the clock stepped back: `core/clock.stamp_after_step_back`): the safety stop's,
    and the person hold's last try and its stops. The gap then runs once from the settled step, never as long as the
    step. Every decision reads its session
    through it, and the runner keeps it when the controller reads the safety gap (`SessionRunner.observe_clock`)."""
    safety = stamp_after_step_back(session.safety_stopped_at, now, safety_resume_gap_s(session))
    tried = stamp_after_step_back(session.hold_tried_at, now, PERSON_HOLD_STOP_GAP_S)
    stops = tuple(stamp_after_step_back(sent, now, PERSON_HOLD_WINDOW_S) or sent for sent in session.hold_stop_times)
    if tried is not None and tried != session.hold_tried_at:
        # The last try's twin among the stops goes with it: a settled stop is found by it and taken out of the count.
        stops = tuple(
            tried if sent == session.hold_tried_at else rebased
            for sent, rebased in zip(session.hold_stop_times, stops, strict=True)
        )
    if (safety, tried, stops) == (session.safety_stopped_at, session.hold_tried_at, session.hold_stop_times):
        return session
    return session.with_changes(safety_stopped_at=safety, hold_tried_at=tried, hold_stop_times=stops)


def window_end_spared(session: ChargeSession) -> bool:
    """Whether a plan window's end leaves the charge running: it is a person's, a Charge-now start's or the sun's, or
    nobody runs one and load balancing holds such a charge back (its regulator still gives it back). The controller
    reads it to choose between the last window's stop and a top-off."""
    owner = session.owner
    if owner in (OWNER_NONE, OWNER_CHARGER_SELF, OWNER_RESTING) and session.balancing_paused:
        owner = session.paused_origin
    return owner in WINDOW_END_SPARED


# ---------------------------------------------------------------------------------------------- decide


def decide(session: ChargeSession, event: Event, now: datetime) -> Decision:
    """The one decision: the session after `event` at `now`, and what the shell is asked to do. Total: every
    event type has a rule; one it does not know is refused (`TypeError`), never guessed."""
    handler = _HANDLERS.get(type(event))
    if handler is None:
        raise TypeError(f"no rule for {type(event).__name__}")
    new, commands = handler(clock_rebased(session, now), event, now)
    return new, commands or (KEEP,)


def _no_balancing(session: ChargeSession) -> ChargeSession:
    return session.with_changes(balancing_paused=False, paused_origin=None)


def _plug_in_ended(session: ChargeSession) -> ChargeSession:
    """The plug-in session ended: every command still awaiting its result was asked for in an earlier one."""
    return session.with_changes(pending=tuple(replace(item, earlier_plug_in=True) for item in session.pending))


def _reset_person_hold(session: ChargeSession) -> ChargeSession:
    return session.with_changes(hold_stop_times=(), hold_tried_at=None, hold_gave_up=False)


def _awaiting(session: ChargeSession, command: PendingCommand) -> tuple[PendingCommand, ...]:
    """The commands awaiting a result, with `command` in place of an earlier one of the same kind and reason."""
    kept = tuple(item for item in session.pending if (item.command, item.reason) != (command.command, command.reason))
    return (*kept, command)


def _start(session: ChargeSession, reason: str, owner_after: str, **pending: object) -> Decision:
    """Ask for a start; whatever balancing paused before is over (`_start_locked`)."""
    command = PendingCommand("start", reason, owner_before=session.owner, owner_after=owner_after, **pending)  # type: ignore[arg-type]
    return _no_balancing(session).with_changes(pending=_awaiting(session, command)), (Start(reason),)


def _claim(session: ChargeSession) -> Decision:
    """Claim a charge running in an open window as the plan's (`controller._claim_locked`). Nothing goes to the
    charger, so what load balancing holds back stays held back, as today's claim leaves it: a charger that reports
    its charge once more before it answers a balancing pause is that pause on its way, and once it is seen off the
    regulator gives the charge back (the night of 2026-11-01)."""
    command = PendingCommand("start", REASON_CLAIM, owner_before=session.owner, owner_after=OWNER_PLAN)
    return session.with_changes(pending=_awaiting(session, command)), (Start(REASON_CLAIM),)


def _stop(session: ChargeSession, reason: str, *, clear_schedule: bool = False, **pending: object) -> Decision:
    command = PendingCommand(
        "stop", reason, owner_before=session.owner, clear_schedule=clear_schedule, **pending  # type: ignore[arg-type]
    )
    return session.with_changes(pending=_awaiting(session, command)), (Stop(reason, clear_schedule),)


def _plug_in(session: ChargeSession, event: PlugIn, now: datetime) -> Decision:
    previous = event.previous
    s = session.with_changes(plugged=True)
    left_on = previous is False and s.owner == OWNER_LEFT_ON
    if previous is False:
        # A new plug-in session: what load balancing held, a safety stop and the hold belong to the one that ended.
        s = _plug_in_ended(
            _no_balancing(s).with_changes(
                held_for_safety=False,
                safety_stopped_at=None,
                safety_stops=0,
                held=False,
                overridden=False,
                guest_met=False,
            )
        )
        if left_on:
            # A charge left on for the car that was unplugged meanwhile, unseen: it was for that car.
            s = s.with_changes(owner=OWNER_NONE)
    if previous is not None:
        # The stops under a person's Stop and what the car ended belong to the plug-in they were in. Not for the
        # first connection known after a restart: nothing says the plug-in changed.
        s = _reset_person_hold(s).with_changes(car_ended=None)
    manual = s.manual
    if manual is not None:
        if manual.scope == SCOPE_NEXT_PLUG_IN and previous is not True:
            # The plug-in a Stop with no car was for (also the first one known after a restart, C1).
            s = s.with_changes(manual=ManualPause(manual.action, SCOPE_PLUG_IN))
        elif manual.scope == SCOPE_PLUG_IN and previous is False:
            # A plug-in after a known unplug: the session the pause was given in is over (an unplug unseen).
            s = s.with_changes(manual=None)
    if left_on:
        return _left_on_stop(s)
    return s, ()


def _unplug(session: ChargeSession, event: Unplug, now: datetime) -> Decision:
    s = _plug_in_ended(_no_balancing(session)).with_changes(
        plugged=False,
        held_for_safety=False,
        safety_stopped_at=None,
        safety_stops=0,
        held=False,
        overridden=False,
        guest_met=False,
    )
    if event.previous is not None:
        s = _reset_person_hold(s).with_changes(car_ended=None)
    manual = s.manual
    if manual is not None and manual.scope == SCOPE_PLUG_IN:
        # The plug-in session the pause was given in is over (also when the first connection known after a
        # restart says no car: it ended while nobody looked).
        s = s.with_changes(manual=None)
    if s.owner == OWNER_PERSON:
        # A person's Start holds until the car is unplugged, also when the unplug is the first connection known
        # after a restart: no charge ran then for a report of the charger off to end, so the next charge the
        # charger begins by itself is its own, never the person's.
        s = s.with_changes(owner=OWNER_NONE)
    elif s.owner == OWNER_LEFT_ON:
        # A charge left on for the car ends with it, and the charger is stopped once.
        return _left_on_stop(s.with_changes(owner=OWNER_NONE))
    return s, ()


def _left_on_stop(session: ChargeSession) -> Decision:
    """The car a charge was left on for (`LeaveOn`) left: the charger is stopped once, as the plan's end would have
    stopped it, so the next car plugged in charges only as a plan, a person or the sun decide (left on, the charger
    would charge it at any price: the hold sees only a charge the charger turns on). Its task decides it again under
    the lock (`RECHECK_LEFT_ON`), through the gate of any automatic stop."""
    if not automatic_allowed(session, GATE_STOP):
        return session, ()
    return _stop(session, REASON_LEFT_ON)


def _connection_unknown(session: ChargeSession, event: ConnectionUnknown, now: datetime) -> Decision:
    return session, ()


def car_away(session: ChargeSession, connected: bool | None) -> bool:
    """Whether no car is at the charger for an automatic start: the charger says so now, or it says nothing now (an
    offline charger, its status unavailable) and the last thing it did say was an unplug. A charger that never
    said (`plugged` `None`, as after a restart, or one that cannot say) is started as before."""
    return connected is False or (connected is None and session.plugged is False)


def _window_start(session: ChargeSession, event: WindowStart, now: datetime) -> Decision:
    blocked = hold_blocked(session, solar_holds=event.solar_holds, plan_auto_owned=event.plan_auto_owned)
    ended_holds = car_ended_holds_window(session, open_window_start=event.open_window_start, facts=CarFacts.of(event))
    if event.trigger not in (TRIGGER_PLUG_IN, TRIGGER_RETRY):
        # The plug-in session a hold belonged to ends where the next window starts.
        s = session.with_changes(held=False, overridden=False)
        if event.target_stopping or event.target_reached:
            return s, ()
        if not automatic_allowed(s, GATE_START):
            # A pause holds Auto (one whose stop failed leaves its plan): no window of it starts (bug 8).
            return s, ()
        if ended_holds:
            return s, ()
        if event.trigger == TRIGGER_REARM and s.balancing_paused:
            # Load balancing holds a charge back: its regulator resumes it, with its own margin and dwell.
            return s, ()
        if car_away(s, event.connected):
            # No car at the charger: nothing to start (a charger takes a start without one and waits). The plug-in
            # inside the window starts it. A charger that says nothing now (offline) counts as what it last said.
            return s, ()
        if event.finished:
            # The car finished the charge itself and a start of this same plan was already tried since, with its level
            # not dropped (the shell's `_finished_repeat`): another start does not change that.
            return s, ()
        if s.owner in WINDOW_START_SPARED:
            # A charge started by hand is not the plan's to take over (its end would stop it).
            return s, ()
        return _start(s, REASON_PLAN_WINDOW, OWNER_PLAN)
    s = session
    if not event.window_open or event.target_stopping:
        return s, ()
    if not automatic_allowed(s, GATE_START):
        return s, ()
    if event.top_off:
        # Past the last window nothing starts: a top-off only lets a running charge finish.
        return s, ()
    if blocked or ended_holds:
        return s, ()
    if event.control_on:
        # The charger began by itself at plug-in: the charge is the plan's (its stops apply). So is one left on after
        # the car ended an earlier plan's charge full.
        if s.owner in CLAIMABLE:
            return _claim(s)
        return s, ()
    if car_away(s, event.connected) or event.start_pending or s.balancing_paused or event.target_reached:
        return s, ()
    if s.owner in WINDOW_START_SPARED:
        return s, ()
    return _start(s, REASON_PLAN_WINDOW, OWNER_PLAN)


def _window_end(session: ChargeSession, event: WindowEnd, now: datetime) -> Decision:
    if (
        event.handed_off
        or event.continued
        or not automatic_allowed(session, GATE_STOP)
        or window_end_spared(session)
    ):
        # The sun carries it, the next plan takes it over, a pause holds the stop, or the charge is not the
        # plan's: it goes on.
        return session, ()
    return _stop(session, REASON_WINDOW_END)


def _final_window_end(session: ChargeSession, event: FinalWindowEnd, now: datetime) -> Decision:
    if event.handed_off or event.continued or not automatic_allowed(session, GATE_STOP):
        # The sun carries it, the next plan takes it over (no stop, no top-off), or a pause holds the stop.
        return session, ()
    if window_end_spared(session):
        # Not the plan's charge: it goes on with no top-off, and the shell ends the plan with no stop.
        return session, ()
    if event.top_off_wanted:
        if session.owner == OWNER_PLAN:
            return session.with_changes(owner=OWNER_TOP_OFF), ()
        return session, ()
    return _stop(session, REASON_FINAL_WINDOW_END, clear_schedule=True)


def _rearm(session: ChargeSession, event: Rearm, now: datetime) -> Decision:
    blocked = hold_blocked(session, solar_holds=event.solar_holds, plan_auto_owned=event.plan_auto_owned)
    if event.past_last:
        if event.top_off_resumes:
            return session, ()
        s = session
        if s.owner == OWNER_TOP_OFF:
            # A stored top-off that is over is forgotten: the charge is the plan's again, and strays.
            s = s.with_changes(owner=OWNER_PLAN)
        strays = s.owner == OWNER_PLAN and event.control_on and not blocked and not event.handed_off
        if strays and automatic_allowed(s, GATE_STOP):
            return _stop(s, REASON_STRAY)
        return s, ()
    spared = (
        # Only the plan's own charge is the plan's to stop: whatever a window's end spares goes on here too.
        session.owner in WINDOW_END_SPARED
        or window_end_spared(session)
        or (session.overridden and session.held)
        or not automatic_allowed(session, GATE_STOP)
        or blocked
        or event.handed_off
        # A charger at rest in its own solar mode has nothing of the plan's to stop.
        or session.owner == OWNER_RESTING
    )
    if spared:
        return session, ()
    if car_away(session, event.connected) and not event.charging:
        # No car at the charger: nothing to stop (a new plan's install after a price update would pause an empty
        # charger). The plug-in decides the car's charge. An offline charger counts as what it last said.
        return session, ()
    return _stop(session, REASON_REARM, was_on=event.charging)


def _person_start(session: ChargeSession, event: PersonStart, now: datetime) -> Decision:
    if event.connected is False:
        # No car: refused, nothing sent and nothing paused (C6).
        return session, ()
    # A person decided to charge: what the car ended before is theirs to overrule.
    return _start(session.with_changes(car_ended=None), REASON_PERSON, OWNER_PERSON)


def _person_stop(session: ChargeSession, event: PersonStop, now: datetime) -> Decision:
    s = _reset_person_hold(session)
    if s.span_pause is None:
        manual = s.manual
        waiting = manual is not None and manual.scope == SCOPE_NEXT_PLUG_IN and event.connected is not True
        scope = SCOPE_NEXT_PLUG_IN if event.connected is False or waiting else SCOPE_PLUG_IN
        # Stored whatever becomes of the stop: the charger is told first, and Stop again is the retry (C3).
        s = s.with_changes(manual=ManualPause(MANUAL_STOP, scope))
    return _stop(s, REASON_PERSON, clear_schedule=True)


def _direct_start(session: ChargeSession, event: DirectStart, now: datetime) -> Decision:
    s = session.with_changes(car_ended=None) if event.manual else session
    owner = OWNER_PERSON if event.manual else ORIGIN_OWNER.get(event.cause or "other", OWNER_CHARGE_NOW)
    return _start(s, REASON_DIRECT, owner)


def _direct_stop(session: ChargeSession, event: DirectStop, now: datetime) -> Decision:
    return _stop(session, REASON_DIRECT, clear_schedule=event.clear_schedule)


def _resume(session: ChargeSession, event: Resume, now: datetime) -> Decision:
    if event.reason == RESUME_FOLLOW:
        return session.with_changes(manual=None), ()
    if event.reason == RESUME_EXPIRED:
        return session.with_changes(span_pause=None), ()
    s = session.with_changes(manual=None, span_pause=None)
    # The person's Resume is their newest word, "let the plan decide again": it ends their Start. The charge it ran is
    # the plan's from now on, and so is one load balancing holds back for it: inside an open window the plan's re-arm
    # keeps it as its own charge, outside every window it stops it as its own stop outside its windows (no notice). No
    # command here: the plan decides, when it is armed again or installed. The car's minimum level, the sun's charge, a
    # Charge-now start and load balancing's pause of any of them are not the person's Start and stay as they are.
    if s.owner == OWNER_PERSON:
        s = s.with_changes(owner=OWNER_PLAN)
    if s.balancing_paused and s.paused_origin == OWNER_PERSON:
        s = s.with_changes(paused_origin=OWNER_PLAN)
    return s, ()


def _pause_choice(session: ChargeSession, event: PauseChoiceMade, now: datetime) -> Decision:
    s = session.with_changes(manual=None, span_pause=event.choice)
    if event.plan_applied:
        return _stop(s, REASON_PAUSE, clear_schedule=True)
    return s, ()


def _strategy_change(session: ChargeSession, event: StrategyChange, now: datetime) -> Decision:
    if session.owner == OWNER_MIN_SOC:
        # The floor's charge is not the plan's: the plan is cleared with no stop, and the floor keeps it.
        return session, ()
    if event.strategy == "solar" and event.plan_applied:
        if event.sun_keeps:
            # The hand-over plan → sun: the plan is cleared with no stop, and the charge is the sun's from now.
            return session.with_changes(owner=OWNER_SOLAR), ()
        return _stop(session, REASON_STRATEGY, clear_schedule=True)
    return session, ()


def _solar_start(session: ChargeSession, event: SolarStart, now: datetime) -> Decision:
    if session.paused or session.guest_met or not event.strategy_ok:
        return session, ()
    return _start(session, REASON_SOLAR, OWNER_SOLAR)


def _solar_stop(session: ChargeSession, event: SolarStop, now: datetime) -> Decision:
    if event.take_over:
        if session.paused or not event.strategy_ok or event.top_off_or_window:
            return session, ()
        if not self_started(
            session, charging=event.charging, start_pending=event.start_pending, stop_recent=event.stop_recent
        ):
            return session, ()
        return _stop(session, REASON_TAKE_OVER)
    if not automatic_allowed(session, GATE_STOP) or session.owner in (OWNER_MIN_SOC, OWNER_LEFT_ON, OWNER_RESTING):
        # Never a charge a person started under their manual pause, nor the floor's, nor one left on for the car, nor
        # a charger at rest in its own solar mode: nothing is left for the sun.
        return session, ()
    return _stop(session, REASON_SOLAR)


def _min_soc_start(session: ChargeSession, event: MinSocStart, now: datetime) -> Decision:
    if car_away(session, event.connected) or not automatic_allowed(session, GATE_START):
        # No car, or a person's pause or Stop (or their Start) holds Auto: the person decided.
        return session, ()
    if session.owner in (OWNER_MIN_SOC, OWNER_PERSON):
        return session, ()
    if session.balancing_paused and session.paused_origin == OWNER_MIN_SOC:
        # Load balancing holds the floor's charge back already: its regulator gives it back.
        return session, ()
    return _start(session, REASON_MIN_SOC, OWNER_MIN_SOC)


def _min_soc_end(session: ChargeSession, event: MinSocEnd, now: datetime) -> Decision:
    if session.owner != OWNER_MIN_SOC:
        return session, ()
    if event.handed_to == HAND_TO_PLAN:
        return session.with_changes(owner=OWNER_PLAN), ()
    if event.handed_to == HAND_TO_SOLAR:
        return session.with_changes(owner=OWNER_SOLAR), ()
    if not automatic_allowed(session, GATE_STOP):
        return session, ()
    return _stop(session, REASON_MIN_SOC)


def _person_hold(
    session: ChargeSession, now: datetime, *, control_on: bool, start_pending: bool, overdue: bool = False
) -> Decision:
    """C7 and R5: under a person's Stop a charge the charger begins is stopped, with a gap and a give-up.

    `overdue`: the stop's task ended a gap ago and no decision of it came back (its re-check could not be fed), so
    the stop awaited is none any more: it is dropped and the stops go on, never held off until the next plug-in."""
    if session.hold_stop_pending and overdue:
        session = session.with_changes(
            hold_stop_pending=False,
            pending=tuple(
                item for item in session.pending if (item.command, item.reason) != ("stop", REASON_PERSON_HOLD)
            ),
        )
    if not session.held_off_by_person:
        return _reset_person_hold(session), ()
    if session.hold_stop_pending or not control_on or session.hold_gave_up:
        return session, ()
    if start_pending or session.start_pending:
        # A start on its way (a person's Start under their own Stop) is never stopped: the report of the charge
        # may come before the start's result does, and today's code reads no start pending once it charges.
        return session, ()
    tried_at = session.hold_tried_at
    if tried_at is not None and (now - tried_at).total_seconds() < PERSON_HOLD_STOP_GAP_S:
        return session, ()
    recent = tuple(sent for sent in session.hold_stop_times if (now - sent).total_seconds() < PERSON_HOLD_WINDOW_S)
    if len(recent) >= PERSON_HOLD_MAX_STOPS:
        return session.with_changes(hold_stop_times=recent, hold_gave_up=True), (Notify(NOTIFY_CHARGER_IGNORES_STOP),)
    # The stop is counted, and its try timed, where it goes out: the task's own decision under the lock
    # (`_recheck`), which a person's Start meanwhile may still call off. Never here as well.
    return (
        session.with_changes(
            hold_stop_times=recent,
            hold_stop_pending=True,
            pending=_awaiting(session, PendingCommand("stop", REASON_PERSON_HOLD, owner_before=session.owner)),
        ),
        (Stop(REASON_PERSON_HOLD),),
    )


def _reported_on(session: ChargeSession, event: ChargerReportedOn, now: datetime) -> Decision:
    s = session
    if s.owner == OWNER_RESTING and not event.rest_mode and not event.start_pending and not s.start_pending:
        # The control left the rest by nobody here (a mode chosen at the charger): a charge that began by itself, as
        # after a control that was off. The rules below hold it once, and take a second start for a person's.
        s = s.with_changes(owner=OWNER_NONE)
        event = replace(event, was_on=False, owned=None)
    if (
        event.rest_mode
        and s.owner in (OWNER_NONE, OWNER_CHARGER_SELF, OWNER_RESTING)
        and not event.start_pending
        and not s.start_pending
    ):
        # The charger rests in its own solar mode: on, with nothing running that anybody asked for. Whatever it
        # charges there is the surplus, and nobody's to hold, claim or stop, under a person's Stop either.
        s = s.with_changes(owner=OWNER_RESTING)
        if event.connected is False:
            s = s.with_changes(held=False, overridden=False)
        return _person_hold(
            s, now, control_on=False, start_pending=event.start_pending, overdue=event.hold_stop_overdue
        )
    if (
        s.owner == OWNER_NONE
        and event.charging
        and not event.start_pending
        and not event.stop_recent
        and not s.start_pending
    ):
        # Nobody here started it: the charger began it by itself (not a start of ours awaiting its result).
        s = s.with_changes(owner=OWNER_CHARGER_SELF)
    if event.connected is False:
        s = s.with_changes(held=False, overridden=False)
    blocked = hold_blocked(s, solar_holds=event.solar_holds, plan_auto_owned=event.plan_auto_owned)
    # A guest car whose amount is delivered is held as a charge outside the windows is, whatever else owns the charger.
    gap = (event.window_ahead_outside and not blocked) or s.guest_met
    owned = event.owned if event.owned is not None else spotnav_owned(s)
    commands: list[Command] = []
    hold = False
    if event.was_on is False and gap and not owned:
        if s.held:
            # Started again after the hold, by nobody here: a person overrode the plan.
            s = s.with_changes(overridden=True)
        else:
            s = s.with_changes(held=True)
            hold = True
    ended_holds = car_ended_holds_window(s, open_window_start=event.open_window_start, facts=CarFacts.of(event))
    unclaimed = (
        s.owner in CLAIMABLE
        and not s.start_pending
        and event.window_open
        and not blocked
        and not ended_holds
    )
    strays = (
        s.owner == OWNER_PLAN
        and event.plan_present
        and not event.in_window
        and not blocked
        and not event.handed_off
    )
    # Each is decided again through the gate when it acts (today's tasks do): a pause holds a claim, and a
    # person's Start is never stopped by the hold or a stray charge's stop.
    if hold:
        if automatic_allowed(s, GATE_STOP):
            s, stop = _stop(s, REASON_HOLD)
            commands.extend(stop)
    elif unclaimed:
        if automatic_allowed(s, GATE_START):
            s, start = _claim(s)
            commands.extend(start)
    elif strays:
        if automatic_allowed(s, GATE_STOP):
            s, stop = _stop(s, REASON_STRAY)
            commands.extend(stop)
    s, held_off = _person_hold(
        s, now, control_on=not event.rest_mode, start_pending=event.start_pending, overdue=event.hold_stop_overdue
    )
    commands.extend(held_off)
    return s, tuple(commands)


def _reported_off(session: ChargeSession, event: ChargerReportedOff, now: datetime) -> Decision:
    if event.notified:
        # The pass that tells readers: a charge that ended by itself must not label the next one. A start the
        # charger has not answered keeps its owner.
        if event.start_pending:
            return session, ()
        return session.with_changes(owner=OWNER_NONE, spotnav_resumed=False), ()
    # Seen off: whatever load balancing gave back has ended (today's `WindowHold.observe` forgets it too).
    s = session.with_changes(overridden=False, spotnav_resumed=False)
    if event.connected is False:
        s = s.with_changes(held=False)
    if not event.start_pending:
        # Seen off with no start of ours on its way: the charge is nobody's any more, so one the charger later
        # begins by itself does not inherit its owner (inside a window it is the plan's, by the claim).
        s = s.with_changes(owner=OWNER_NONE)
    return _person_hold(s, now, control_on=False, start_pending=event.start_pending)


def _reported_unreadable(session: ChargeSession, event: ChargerReportedUnreadable, now: datetime) -> Decision:
    # Nothing is known of the charge; a report with no car still ends the hold and its override, as a readable one
    # does (before its own hold), and as today's `WindowHold.observe` does with a control it cannot read.
    if event.connected is False:
        return session.with_changes(held=False, overridden=False), ()
    return session, ()


def _car_ended(session: ChargeSession, event: CarEnded, now: datetime) -> Decision:
    if event.plan:
        # The plan's charge, which the car stopped taking in an open window: the record (R3) only. Also one load
        # balancing holds back (owned by nobody while it waits), whose battery probes the car refused.
        held_back = session.balancing_paused and session.paused_origin == OWNER_PLAN
        if session.owner != OWNER_PLAN and not held_back:
            return session, ()
        return session.with_changes(car_ended=_ended_record(event, now)), ()
    if not session.person_started:
        return session, ()
    return session.with_changes(manual=None, car_ended=_ended_record(event, now)), ()


def _ended_record(event: CarEnded, now: datetime) -> EndedRecord:
    """The car-ended record an end starts now, with the facts the shell read for it."""
    wait = (
        None
        if event.wait_target is None
        else CarEndedWait(target=event.wait_target, level=event.wait_level, estimated=event.wait_estimated)
    )
    return EndedRecord(
        at=now,
        soc=event.soc,
        vehicle=event.vehicle,
        wait=wait,
        plan_done_until=event.plan_done_until if event.plan else None,
    )


def _car_limit_raised(session: ChargeSession, event: CarLimitRaised, now: datetime) -> Decision:
    record = session.car_ended
    if record is None or (record.wait is None and not record.plan_done):
        return session, ()
    return session.with_changes(car_ended=replace(record, wait=None, plan_done_until=None)), ()


def _car_level_read(session: ChargeSession, event: CarLevelRead, now: datetime) -> Decision:
    # A level read after the end that is not full for the plan ends the wait: the windows charge the car again (the one
    # open at the end stays skipped, `car_ended_holds_window`). A full one ends the plan by the target's own event.
    # The same level ends a plan done for the plug-in (`car_ended_done_for_session`): the car has room.
    record = session.car_ended
    facts = CarFacts(car_level=event.car_level, car_level_at=event.car_level_at, car_level_full=event.car_level_full)
    if record is None or (record.wait is None and not record.plan_done):
        return session, ()
    if not car_level_since(record, facts) or event.car_level_full:
        return session, ()
    return session.with_changes(car_ended=replace(record, wait=None, plan_done_until=None)), ()


def _balancing_pause(session: ChargeSession, event: BalancingPause, now: datetime) -> Decision:
    return _stop(session, REASON_BALANCING, was_on=event.was_on, code=event.code)


def _balancing_resume(session: ChargeSession, event: BalancingResume, now: datetime) -> Decision:
    origin = session.paused_origin
    gate = GATE_PERSON_RESUME if origin == OWNER_PERSON else GATE_BALANCING_RESUME
    if not automatic_allowed(session, gate) or not session.balancing_paused or event.charging:
        return session, ()
    if session.guest_met and origin not in WINDOW_START_SPARED:
        # The guest's amount is delivered: only a charge a person started is given back.
        return session, ()
    if session.held_for_safety and session.safety_stopped_at is not None:
        # A stop stamped after now (the system clock stepped back) has not served its gap either; one stamped further
        # ahead than the gap was taken as stamped now (`clock_rebased`).
        since = (now - session.safety_stopped_at).total_seconds()
        if since < safety_resume_gap_s(session):
            return session, ()
    # The charge balancing paused goes on as what it was; nobody's stays nobody's (the charger's own once it is
    # seen charging), never a Charge-now start a window's end would spare.
    return _start(session, REASON_BALANCING_RESUME, origin or OWNER_NONE, paused_origin=origin)


def _balancing_dropped(session: ChargeSession, event: BalancingDropped, now: datetime) -> Decision:
    # The wish to charge is gone: the charge is not one to resume any more, and nobody's it was is forgotten.
    return _no_balancing(session), ()


def _target_reached(session: ChargeSession, event: TargetReached, now: datetime) -> Decision:
    if event.gated and not automatic_allowed(session, GATE_STOP):
        return session, ()
    return _stop(session, REASON_TARGET, clear_schedule=True)


def _need_met(session: ChargeSession, event: NeedMet, now: datetime) -> Decision:
    blocked = hold_blocked(session, solar_holds=event.solar_holds, plan_auto_owned=event.plan_auto_owned)
    if session.owner == OWNER_PLAN and event.control_on and not blocked and not event.handed_off:
        return _stop(session, REASON_NEED_MET, clear_schedule=True)
    if session.owner == OWNER_TOP_OFF:
        return session.with_changes(owner=OWNER_PLAN), ()
    return session, ()


def _plan_superseded(session: ChargeSession, event: PlanSuperseded, now: datetime) -> Decision:
    """The plan's own charge is stopped, as a need met stops it; a person's Start, a Charge-now start, the car's
    minimum level, the sun's charge (or the hybrid hand-off) and a top-off go on: only the plan is cleared."""
    blocked = hold_blocked(session, solar_holds=event.solar_holds, plan_auto_owned=event.plan_auto_owned)
    if session.owner == OWNER_PLAN and event.control_on and not blocked and not event.handed_off:
        return _stop(session, REASON_SUPERSEDED, clear_schedule=True)
    if session.owner == OWNER_TOP_OFF:
        return session.with_changes(owner=OWNER_PLAN), ()
    return session, ()


def _guest_met(session: ChargeSession, event: GuestMet, now: datetime) -> Decision:
    """A guest car's amount is delivered: its charge is stopped and the plan cleared, unless a person's Start or a
    Charge-now start runs it; from now until the unplug nothing automatic starts the charger (`automatic_allowed`).
    What load balancing holds back for such a charge is not given back. `met` false: the guest plan ended."""
    if not event.met:
        return session.with_changes(guest_met=False), ()
    s = session.with_changes(guest_met=True)
    if s.balancing_paused and s.paused_origin not in WINDOW_START_SPARED:
        s = _no_balancing(s)
    if (
        event.control_on
        and s.owner not in WINDOW_START_SPARED
        and not event.start_pending
        and not s.start_pending
        and not event.stop_recent
        and automatic_allowed(s, GATE_STOP)
    ):
        return _stop(s, REASON_GUEST_MET, clear_schedule=True)
    return s, ()


def _top_off_end(session: ChargeSession, event: TopOffEnd, now: datetime) -> Decision:
    if not event.valid or not automatic_allowed(session, GATE_STOP):
        return session, ()
    return _stop(session, REASON_TOP_OFF_END, clear_schedule=True)


def _leave_on(session: ChargeSession, event: LeaveOn, now: datetime) -> Decision:
    """A plan that charges to the car's own limit ends with the car drawing nothing by itself: its charge is left on
    (`OWNER_LEFT_ON`), with no command. Only the plan's own charge or its top-off, not under a pause, not a delivered
    guest's, not one load balancing holds back, nor with a start of ours on its way: else nothing changes, and the
    shell ends the plan as before."""
    if session.owner not in (OWNER_PLAN, OWNER_TOP_OFF) or session.paused or session.guest_met:
        return session, ()
    if session.balancing_paused or session.start_pending:
        return session, ()
    return session.with_changes(owner=OWNER_LEFT_ON), ()


def _plan_installed(session: ChargeSession, event: PlanInstalled, now: datetime) -> Decision:
    s = session.with_changes(owner=OWNER_PLAN) if session.owner == OWNER_TOP_OFF else session
    record = s.car_ended
    if event.need_changed and record is not None and record.plan_done:
        # A plan for another need or departure: the car's end made the one before done, not this one.
        s = s.with_changes(car_ended=replace(record, plan_done_until=None))
    if not event.window_open:
        # A new plan with no window open now ends the wish a balancing pause interrupted: nothing is held back, and
        # whose charge it was goes with it (`paused_origin` is set only while `balancing_paused`).
        s = _no_balancing(s)
    return s, ()


def _plan_dropped(session: ChargeSession, event: PlanDropped, now: datetime) -> Decision:
    if session.owner == OWNER_TOP_OFF:
        return session.with_changes(owner=OWNER_PLAN), ()
    return session, ()


def _restart(session: ChargeSession, event: Restart, now: datetime) -> Decision:
    # What today keeps in memory only is gone; the connection is unknown until the charger states one.
    s = _reset_person_hold(session).with_changes(
        plugged=None,
        hold_stop_pending=False,
        held_for_safety=False,
        safety_stopped_at=None,
        safety_stops=0,
        spotnav_resumed=False,
        pending=(),
    )
    if event.legacy_person_stop and not s.paused:
        s = s.with_changes(manual=ManualPause(MANUAL_STOP, SCOPE_PLUG_IN))
    return s, ()


def _timer(session: ChargeSession, event: Timer, now: datetime) -> Decision:
    return _person_hold(
        session, now, control_on=event.control_on, start_pending=event.start_pending, overdue=event.hold_stop_overdue
    )


def _recheck(session: ChargeSession, event: Recheck, now: datetime) -> Decision:
    """A background task decides again, under the boundary's lock, whether its command is still due (today's
    tasks re-check their facts the same way). The command the report or the timer asked for is this task's: it is
    taken back first and asked for again only when it is still due, so a task that sends nothing leaves nothing
    awaited. What the task then sent comes back as a `CommandResult`."""
    what = event.what
    command = "start" if what == RECHECK_CLAIM else "stop"
    s = session.with_changes(
        pending=tuple(item for item in session.pending if (item.command, item.reason) != (command, what))
    )
    if what == RECHECK_PERSON_HOLD:
        s = s.with_changes(hold_stop_pending=False)
    blocked = hold_blocked(s, solar_holds=event.solar_holds, plan_auto_owned=event.plan_auto_owned)
    if what == RECHECK_HOLD:
        # A window opened, something else took the charger, SpotNav started the charge, or it is off by now. A charge
        # a person started again after the hold is theirs (`overridden`). The stop is the plug-in's one hold: also when
        # it holds a charge that ran before Auto's wait for prices was known (`look_at_price_wait`), the report
        # having found no window ahead then.
        owned = event.owned if event.owned is not None else spotnav_owned(s)
        if (
            automatic_allowed(s, GATE_STOP)
            and ((event.window_ahead_outside and not blocked) or s.guest_met)
            and not owned
            and not s.overridden
            and event.control_on
            and s.owner != OWNER_RESTING
        ):
            return _stop(s.with_changes(held=True), REASON_HOLD)
        return s, ()
    if what == RECHECK_STRAY:
        # A plan installed meanwhile with a window open now, a top-off, the sun's hand-off, or the charge ended.
        if (
            automatic_allowed(s, GATE_STOP)
            and s.owner == OWNER_PLAN
            and event.plan_present
            and event.control_on
            and not event.in_window
            and not blocked
            and not event.handed_off
            and not event.top_off
        ):
            return _stop(s, REASON_STRAY)
        return s, ()
    if what == RECHECK_CLAIM:
        ended_holds = car_ended_holds_window(s, open_window_start=event.open_window_start, facts=CarFacts.of(event))
        if (
            automatic_allowed(s, GATE_START)
            and event.control_on
            and s.owner in CLAIMABLE
            and not s.start_pending
            and event.window_open
            and not blocked
            and not ended_holds
        ):
            return _claim(s)
        return s, ()
    if what == RECHECK_PERSON_HOLD:
        # A person's Start replaced their Stop meanwhile (it never lands between this and the stop), or a start of
        # theirs is still on its way: nothing is stopped. The gap and the give-up were decided when it was spawned;
        # the stop is counted here, the one place it goes out, taken or not (a stop that raised may still have
        # stopped the charger).
        if (
            automatic_allowed(s, GATE_STOP)
            and s.held_off_by_person
            and event.control_on
            and not event.start_pending
            and not s.start_pending
        ):
            return (
                s.with_changes(
                    hold_stop_times=(*s.hold_stop_times, now),
                    hold_tried_at=now,
                    hold_stop_pending=True,
                    pending=_awaiting(s, PendingCommand("stop", REASON_PERSON_HOLD, owner_before=s.owner)),
                ),
                (Stop(REASON_PERSON_HOLD),),
            )
        return s, ()
    if what == RECHECK_LEFT_ON:
        # The car a charge was left on for left: unplugged (the charge nobody's since), or the charger said nothing
        # for a while and a car may have left and another come unseen (still left on). The charger is stopped once,
        # with nothing taking it meanwhile: a plan's window that claimed or started it, a person's Start, the sun, a
        # start of ours on its way, or the charge already off. Never a person's Stop: the plan-end stop of SpotNav's.
        if (
            automatic_allowed(s, GATE_STOP)
            and s.owner in (OWNER_NONE, OWNER_LEFT_ON)
            and event.control_on
            and not event.start_pending
            and not s.start_pending
        ):
            return _stop(s.with_changes(owner=OWNER_NONE), REASON_LEFT_ON)
        return s, ()
    # A task this core does not know sends nothing.
    return s, ()


#: The starts that leave a balancing pause as it is: the regulator's own resume, and a claim, which sends nothing.
_STARTS_KEEPING_PAUSE: Final = frozenset({REASON_BALANCING_RESUME, REASON_CLAIM})


def _started_after(session: ChargeSession, command: PendingCommand) -> bool:
    """Whether a start that goes to the charger, other than load balancing's resume, was asked for after `command`
    and awaits its result. A claim sends nothing (`_claim`): it never ends what load balancing holds back (a charger
    that reported its charge once more between two pauses of it, 2026-11-17)."""
    later = session.pending[session.pending.index(command) + 1 :] if command in session.pending else ()
    return any(item.command == "start" and item.reason not in _STARTS_KEEPING_PAUSE for item in later)


def _command_result(session: ChargeSession, event: CommandResult, now: datetime) -> Decision:
    pending = next(
        (item for item in session.pending if (item.command, item.reason) == (event.command, event.reason)), None
    )
    if pending is not None:
        s = session.with_changes(pending=tuple(item for item in session.pending if item is not pending))
    else:
        s = session
    # The plug-in the command was asked for in ended before its result (an unplug, also one followed by a new
    # plug-in, decided meanwhile): load balancing holds nothing back for it, as today's code checks the plug-in the
    # command began in (`_session_generation`). The command's own record says so when the core asked for it before
    # the plug-in ended; the result says so when the shell decided it before but fed it after (`earlier_plug_in`).
    # With neither, a car known gone says the same.
    car_gone = event.earlier_plug_in or (pending.earlier_plug_in if pending is not None else s.plugged is False)
    if event.command == "start":
        if event.reason == REASON_BALANCING_RESUME:
            if event.executed and event.rested:
                # A charger stopped at rest is given back its rest, not a charge: at rest again, and nothing of
                # SpotNav's runs there (`spotnav_resumed` is for a charge).
                return (
                    _no_balancing(s).with_changes(owner=OWNER_RESTING, held_for_safety=False, spotnav_resumed=False),
                    (),
                )
            if event.executed:
                owner = pending.owner_after if pending is not None and pending.owner_after else s.owner
                return (
                    _no_balancing(s).with_changes(
                        owner=owner, held_for_safety=False, spotnav_resumed=owner not in SPOTNAV_OWNERS
                    ),
                    (),
                )
            if car_gone:
                return _no_balancing(s), ()
            origin = pending.paused_origin if pending is not None else s.paused_origin
            return s.with_changes(balancing_paused=True, paused_origin=origin), ()
        owner_after = pending.owner_after if pending is not None else _START_OWNER.get(event.reason)
        if event.executed:
            s = s.with_changes(spotnav_resumed=False)
            if owner_after is not None:
                s = s.with_changes(owner=owner_after)
        elif event.balancing_held:
            if not car_gone:
                # Held back for want of room: still that charge, waiting for the regulator.
                s = s.with_changes(balancing_paused=True, paused_origin=owner_after)
        else:
            return s, ()
        if (
            event.reason == REASON_PERSON
            and (event.earlier_plug_in or (pending is not None and pending.earlier_plug_in))
            and s.plugged is False
        ):
            # A person's Start whose car was unplugged before its result (a connector that said nothing until the Start
            # turned it on, or an unplug while the Start was on its way): it ends with that plug-in as if the unplug
            # had come after it, so neither the Start's pause nor its charge outlives the car it was for, and a Stop it
            # replaced is over too. A span pause they chose is kept. A car plugged in since is the one the person
            # started for (a charger that saw it only once the Start turned it on): the Start holds for it, below.
            return _reset_person_hold(s).with_changes(manual=None, owner=OWNER_NONE), ()
        if event.reason == REASON_PERSON and s.span_pause is None:
            # The person owns the charger for the plug-in session (A); a span pause they chose is kept.
            s = s.with_changes(manual=ManualPause(MANUAL_START, SCOPE_PLUG_IN))
        if event.reason == REASON_PERSON:
            # The person acted: the stops under their earlier Stop start afresh (a report decided after the Start
            # would, but one that landed while it was on its way still saw the Stop).
            s = _reset_person_hold(s)
        return s, ()
    if event.reason == REASON_PERSON_HOLD:
        s = s.with_changes(hold_stop_pending=False)
        if event.settled and s.hold_tried_at in s.hold_stop_times:
            # Nothing went out (a stop of ours still settles): no stop the charger could have ignored. The try
            # still holds the gap.
            times = list(s.hold_stop_times)
            times.remove(s.hold_tried_at)
            s = s.with_changes(hold_stop_times=tuple(times))
    if not event.executed:
        # A stop that never went out is not done: the owner is kept (I4, bug 3).
        return s, ()
    # A stop that went out (or found nothing to stop): whatever load balancing gave back is SpotNav's no more.
    s = s.with_changes(spotnav_resumed=False)
    if event.unobserved and not (pending is not None and pending.clear_schedule):
        # Nothing was sent and nothing says whether the charge still runs: its owner is kept until it can be seen.
        return _no_balancing(s), ()
    # A stop carried out as a rest leaves the charger on in its own solar mode: at rest, not off.
    s = _no_balancing(s).with_changes(owner=OWNER_RESTING if event.rested else OWNER_NONE)
    if pending is not None and event.reason == REASON_BALANCING and not car_gone:
        if _started_after(session, pending):
            # A start asked for after this pause, still on its way (a person's Start that waited for the pause's
            # stop): it goes out after the stop and ends what load balancing held back, as `_start_locked` clears it
            # then. Nothing is held back for the regulator to give back.
            pass
        elif session.balancing_paused:
            # A repeat pause of a charge balancing already holds back (`_regulated_stop`): still that charge. A safety
            # stop among them is one more: its gap runs from it.
            s = s.with_changes(balancing_paused=True, paused_origin=session.paused_origin)
            if pending.code != "pause":
                s = s.with_changes(held_for_safety=True, safety_stopped_at=now, safety_stops=s.safety_stops + 1)
        elif pending.was_on and (
            (
                pending.owner_before not in (OWNER_NONE, OWNER_RESTING)
                and (
                    pending.code == "pause"
                    or pending.owner_before in SAFETY_STOP_HELD
                    or _persons_own_charge(session, pending)
                )
            )
            or (pending.owner_before == OWNER_RESTING and not event.rested)
        ):
            # Load balancing holds the charge back (a safety stop of a person's, the plan's or a top-off's charge
            # too, P3 and 2.5.7): its regulator gives it back what it was, a safety stop no sooner than its gap and
            # with its margin and dwell. Never a charge whose owner was cleared (the window's end, a new plan,
            # while the charger had not answered a stop of ours): a repeat pause of it holds back nothing wanted.
            # A charger at rest in its own solar mode that was stopped all the same (an overload: what it drew
            # there was too much for the fuse) is held back too, as nobody's: only the regulator's resume, with
            # room for its whole current, puts it back in that mode. One the pause only rested again holds nothing.
            origin = (
                OWNER_PERSON
                if _persons_own_charge(session, pending)
                else pending.owner_before if pending.owner_before in SPOTNAV_OWNERS else None
            )
            safety = pending.code != "pause"
            s = s.with_changes(
                balancing_paused=True,
                paused_origin=origin,
                held_for_safety=safety,
                safety_stopped_at=now if safety else s.safety_stopped_at,
                safety_stops=s.safety_stops + 1 if safety else s.safety_stops,
            )
    elif pending is not None and event.reason == REASON_REARM and pending.was_on and not car_gone:
        # A charge that ran was stopped outside the windows: the rest of the plug-in session is held, never for a
        # plug-in that ended before the result came back (the hold belongs to the one it was made in).
        s = s.with_changes(held=True, overridden=False)
    return s, ()


def _persons_own_charge(session: ChargeSession, pending: PendingCommand) -> bool:
    """Whether a stop load balancing sent stopped a charge the charger was seen to begin by itself while a person's
    Start stood: that charge is the person's (their Start answered late, a DC charger's handshake), so the stop holds
    it back as theirs, and it is never taken for the car ending their charge. Under their Stop it is not theirs."""
    return pending.owner_before == OWNER_CHARGER_SELF and session.person_started


_HANDLERS: Final[dict[type[Event], Callable[[ChargeSession, Event, datetime], Decision]]] = {
    PlugIn: _plug_in,  # type: ignore[dict-item]
    Unplug: _unplug,  # type: ignore[dict-item]
    ConnectionUnknown: _connection_unknown,  # type: ignore[dict-item]
    WindowStart: _window_start,  # type: ignore[dict-item]
    WindowEnd: _window_end,  # type: ignore[dict-item]
    FinalWindowEnd: _final_window_end,  # type: ignore[dict-item]
    Rearm: _rearm,  # type: ignore[dict-item]
    PersonStart: _person_start,  # type: ignore[dict-item]
    PersonStop: _person_stop,  # type: ignore[dict-item]
    DirectStart: _direct_start,  # type: ignore[dict-item]
    DirectStop: _direct_stop,  # type: ignore[dict-item]
    Resume: _resume,  # type: ignore[dict-item]
    PauseChoiceMade: _pause_choice,  # type: ignore[dict-item]
    StrategyChange: _strategy_change,  # type: ignore[dict-item]
    SolarStart: _solar_start,  # type: ignore[dict-item]
    SolarStop: _solar_stop,  # type: ignore[dict-item]
    MinSocStart: _min_soc_start,  # type: ignore[dict-item]
    MinSocEnd: _min_soc_end,  # type: ignore[dict-item]
    ChargerReportedOn: _reported_on,  # type: ignore[dict-item]
    ChargerReportedOff: _reported_off,  # type: ignore[dict-item]
    ChargerReportedUnreadable: _reported_unreadable,  # type: ignore[dict-item]
    CarEnded: _car_ended,  # type: ignore[dict-item]
    CarLevelRead: _car_level_read,  # type: ignore[dict-item]
    CarLimitRaised: _car_limit_raised,  # type: ignore[dict-item]
    BalancingPause: _balancing_pause,  # type: ignore[dict-item]
    BalancingResume: _balancing_resume,  # type: ignore[dict-item]
    BalancingDropped: _balancing_dropped,  # type: ignore[dict-item]
    TargetReached: _target_reached,  # type: ignore[dict-item]
    NeedMet: _need_met,  # type: ignore[dict-item]
    PlanSuperseded: _plan_superseded,  # type: ignore[dict-item]
    GuestMet: _guest_met,  # type: ignore[dict-item]
    TopOffEnd: _top_off_end,  # type: ignore[dict-item]
    LeaveOn: _leave_on,  # type: ignore[dict-item]
    PlanInstalled: _plan_installed,  # type: ignore[dict-item]
    PlanDropped: _plan_dropped,  # type: ignore[dict-item]
    Restart: _restart,  # type: ignore[dict-item]
    Timer: _timer,  # type: ignore[dict-item]
    Recheck: _recheck,  # type: ignore[dict-item]
    CommandResult: _command_result,  # type: ignore[dict-item]
}
