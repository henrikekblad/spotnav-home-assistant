"""What is decided again later, as pure decisions (the shell: `execution/controller/retries.py`): a window's start
that did not take (how often, when, and why not again), the plan's charge load balancing stopped in an open window,
an automatic stop the charger did not take, and a command owed to a charger that is not ready.

A decision that reads many facts takes them as a `Protocol` of read-only attributes, read in the order the rule
names them and no further than it needs: the shell's view reads each from the charger only when asked (some move
what they read, as a car's level moves its estimate's anchor), a test passes plain values."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Protocol


def start_retry_limit(*, toggle_buttons: bool, sequence: Sequence[float]) -> int:
    """How many times a window's start is sent again: once on a charger whose start button toggles (its start presses
    its stop first), else once per wait of the sequence."""
    return 1 if toggle_buttons else len(sequence)


def start_retry_delay_s(
    *, since: datetime | None, count: int, limit: int, sequence: Sequence[float], now: datetime
) -> float | None:
    """The wait (seconds, never negative) until the next retry of a window's start, or `None` once none is due (no
    sequence running, or the last retry went out)."""
    if since is None or count >= limit:
        return None
    due = since + timedelta(seconds=sequence[count])
    return max(0.0, (due - now).total_seconds())


class StartRetryFacts(Protocol):
    """What a window start's retry reads, each only when the rule gets to it."""

    @property
    def allowed(self) -> bool: ...  # Auto's gate, and the core's person intent
    @property
    def charging(self) -> bool: ...
    @property
    def window_end(self) -> datetime | None: ...  # the end of the window open now
    @property
    def retry_window_end(self) -> datetime | None: ...  # the end of the window the sequence is for
    @property
    def top_off(self) -> bool: ...
    @property
    def connected(self) -> bool | None: ...
    @property
    def held_by_charger(self) -> bool: ...
    @property
    def charger_disabled(self) -> bool: ...
    @property
    def finished(self) -> bool: ...  # the car finished, or the charger wants it replugged
    @property
    def connector_status(self) -> str | None: ...
    @property
    def balancing_paused(self) -> bool: ...
    @property
    def hold_blocked(self) -> bool: ...
    @property
    def car_ended_holds(self) -> bool: ...
    @property
    def control_on(self) -> bool: ...
    @property
    def ready(self) -> bool: ...


def start_retry_refused(facts: StartRetryFacts) -> str | None:
    """Why a window's start is not sent again now (the sequence ends), or `None`. The retry itself is the plug-in's
    start, which checks everything again; these are the reasons sending it again would change nothing."""
    if not facts.allowed:
        return "auto_paused"
    if facts.charging:
        return "charging"
    window_end = facts.window_end
    if window_end is None or window_end != facts.retry_window_end or facts.top_off:
        return "window_over"
    if facts.connected is False:
        return "unplugged"
    if facts.held_by_charger:
        # The charger's own scheduler or load balancer took the start and holds it: sending it again releases nothing.
        return "held_by_charger"
    if facts.charger_disabled:
        return "charger_disabled"
    if facts.finished:
        # The car finished (or the charger wants it replugged): a start does not change that.
        return "finished"
    status = facts.connector_status
    if status is not None and status.lower() == "suspendedev":
        # The car refuses the charge (full, or its own timer): sending the start again does not change that.
        return "car_refuses"
    if facts.balancing_paused:
        # Load balancing holds the charge back: its regulator resumes it, with its own margin and dwell.
        return "balancing_paused"
    if facts.hold_blocked:
        return "owned_elsewhere"
    if facts.car_ended_holds:
        return "car_ended"
    if facts.control_on:
        # The charge control already reads on while the charger idles: no stop-and-start kick is sent.
        return "control_on"
    if not facts.ready:
        return "not_ready"
    return None


class UnheldFacts(Protocol):
    """What the look at a charge load balancing stopped in an open window reads, each only when the rule gets to it."""

    @property
    def shut_down(self) -> bool: ...
    @property
    def plan(self) -> bool: ...
    @property
    def top_off(self) -> bool: ...
    @property
    def window_open(self) -> bool: ...
    @property
    def command_on_its_way(self) -> bool: ...  # a stop or a start of ours, or a feed the core has not decided
    @property
    def balancing_paused(self) -> bool: ...  # on the core's record
    @property
    def start_retry_running(self) -> bool: ...
    @property
    def own_stop(self) -> bool: ...
    @property
    def nobodys(self) -> bool: ...  # the core's owner is nobody
    @property
    def control_observation(self) -> bool | None: ...
    @property
    def control_on(self) -> bool: ...
    @property
    def connected(self) -> bool | None: ...
    @property
    def plan_expects_charge(self) -> bool: ...


def window_charge_unheld(facts: UnheldFacts) -> bool | None:
    """Whether the plan's charge is off in an open window by a stop of ours, with nothing holding it back and nothing
    bringing it on (no balancing pause on record, no start's retry running, nobody's charge, the plan still expecting
    it), only with the car known plugged in, the control read off and the stopped state SpotNav's own. `None` while a
    command of ours is on its way: nothing can be said yet."""
    if facts.shut_down or not facts.plan or facts.top_off or not facts.window_open:
        return False
    if facts.command_on_its_way:
        return None
    return (
        not facts.balancing_paused
        and not facts.start_retry_running
        and facts.own_stop
        and facts.nobodys
        and facts.control_observation is False
        and not facts.control_on
        and facts.connected is True
        and facts.plan_expects_charge
    )


UnheldAction = Literal["again", "relook", "nothing", "once_only", "restart"]


@dataclass(frozen=True, slots=True)
class UnheldStep:
    """What the look at a stopped charge does next: look `again` (a command still on its way, `tries` counted),
    `relook` once at a slow charger still reading on, `nothing`, nothing more in this window (`once_only`), or decide
    the window's start again (`restart`). `tries` is the count it leaves."""

    action: UnheldAction
    tries: int


def unheld_step(
    unheld: bool | None,
    *,
    tries: int,
    max_tries: int,
    own_stop: bool,
    control_observation: bool | None,
    relooked: bool,
    window_end: datetime | None,
    restarted_window_end: datetime | None,
) -> UnheldStep:
    """The step after one look (`window_charge_unheld`): a look that could say nothing is taken again up to
    `max_tries` times; a charge not unheld is looked at once more when a slow charger still reads on after our pause;
    an unheld charge has its window's start decided again, once per window."""
    if unheld is None:
        tries += 1
        return UnheldStep("again" if tries < max_tries else "nothing", tries)
    if not unheld:
        if own_stop and control_observation is True and not relooked:
            return UnheldStep("relook", 0)
        return UnheldStep("nothing", 0)
    if window_end == restarted_window_end:
        return UnheldStep("once_only", 0)
    return UnheldStep("restart", 0)


StopCheck = Literal["none", "given_up", "again"]


def stop_check(
    *,
    check_sent_at: datetime | None,
    stop_sent_at: datetime | None,
    shut_down: bool,
    charging: bool,
    start_sent_at: datetime | None,
    tries: int,
    max_tries: int,
) -> StopCheck:
    """The look at an automatic stop that went out (`check_sent_at`): a charge still running, never seen off since,
    with no stop or start of ours after it, did not take the stop: decided `again`, at most `max_tries` times, then
    left (`given_up`) to the next report or plan. `none` otherwise."""
    if check_sent_at is None or shut_down or not charging or stop_sent_at != check_sent_at:
        return "none"
    if start_sent_at is not None and start_sent_at >= check_sent_at:
        return "none"
    return "given_up" if tries >= max_tries else "again"


@dataclass(frozen=True, slots=True)
class OwedWait:
    """A wait for a charger that is not ready: whether it continues an outage whose last wait ended less than the gap
    ago (logged at debug level only), and the waits of that outage so far."""

    same_outage: bool
    waits: int


def owed_wait(*, now: datetime, last_ended_at: datetime | None, gap_s: float, waits: int) -> OwedWait:
    """A new wait for a charger that is not ready: one beginning within `gap_s` of the last one's end is the same
    outage (a link that keeps dropping) and counted on; any other starts the count afresh."""
    same = last_ended_at is not None and (now - last_ended_at).total_seconds() < gap_s
    return OwedWait(same, waits + 1 if same else 1)


OwedLevel = Literal["debug", "info", "warning"]


def owed_near_start(*, started_at: datetime | None, now: datetime, window_s: float) -> bool:
    """Whether a wait begins near a start: within `window_s` of the controller's start (a start of Home Assistant,
    or of the integration). An OCPP charger reconnects within a minute or so of Home Assistant's own start."""
    return started_at is not None and (now - started_at).total_seconds() < window_s


def owed_log_level(*, same_outage: bool, offline: bool, near_start: bool = False) -> OwedLevel:
    """How a new wait is told: a wait of an outage already told at debug level; a charger that is offline (its
    integration loaded, its entities unavailable) as a warning, unless the wait begins near a start (`near_start`:
    an OCPP charger reconnects a minute or so after Home Assistant starts); one whose integration has not loaded yet
    (right after a restart, it loads within seconds) at info level. A wait told at info level is warned of later
    only if it lasts (`owed_late_warning_due`)."""
    if same_outage:
        return "debug"
    return "warning" if offline and not near_start else "info"


def owed_late_warning_due(*, ready: bool, since: datetime, now: datetime, warn_s: float) -> bool:
    """Whether a wait told at info level is warned of now: the charger is still not ready `warn_s` after it began."""
    return not ready and (now - since).total_seconds() >= warn_s


OwedAction = Literal["none", "cancel", "settle", "keep", "give_up", "wait"]


@dataclass(frozen=True, slots=True)
class OwedTick:
    """One look for what is owed: nothing to do (`none`), nothing owed any more (`cancel`), the charger ready for the
    owed `command` and/or `current` (`settle`), a command kept owed while a window of the plan is open (`keep`), the
    wait given up (`give_up`), or go on waiting (`wait`)."""

    action: OwedAction
    command: bool = False
    current: bool = False


def owed_tick(
    *,
    since: datetime | None,
    shut_down: bool,
    settling: bool,
    owed_command: bool,
    owed_current: bool,
    ready: bool,
    current_ready: bool,
    now: datetime,
    give_up_s: float,
    window_open: bool,
) -> OwedTick:
    """A decision whose charger is ready now is taken again (a session's current needs its current path ready too);
    a wait past `give_up_s` is given up on, unless a command is owed while a window of the plan is open (its start is
    owed until the window ends)."""
    if since is None or shut_down or settling:
        return OwedTick("none")
    if not (owed_command or owed_current):
        return OwedTick("cancel")
    command = owed_command and ready
    current = owed_current and ready and current_ready
    if command or current:
        return OwedTick("settle", command=command, current=current)
    if (now - since).total_seconds() >= give_up_s:
        return OwedTick("keep" if owed_command and window_open else "give_up")
    return OwedTick("wait")


def owed_current_written(
    *, current: bool, amps: int | None, origin: str | None, balancing_paused: bool, can_set: bool
) -> bool:
    """Whether a session's owed current is written once the charger is ready: as the request stands now, only while a
    charge of ours runs, load balancing does not hold it paused and the charger takes a current."""
    return current and amps is not None and origin is not None and not balancing_paused and can_set
