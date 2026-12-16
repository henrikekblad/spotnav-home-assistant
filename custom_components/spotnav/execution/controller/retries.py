"""What is decided again later: a window's start that did not take (`START_RETRY_AFTER_S`), the plan's charge load
balancing stopped in an open window, an automatic stop not executed or not taken, and a command owed to a charger
that is not ready."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.core import callback, HassJob
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from ..charger_connection import FINISHED as CONNECTION_FINISHED
from ..charger_profiles import PATH_BUTTONS_TOGGLE
from ..chargers.base import WRITE_SESSION_START
from ...core import events as core_events
from ...core.session import OWNER_NONE
from .const import (
    AUTOMATIC_START,
    AUTOMATIC_STOP,
    OWED_CHECK_S,
    OWED_GIVE_UP_S,
    OWED_NOT_LOADED_WARN_S,
    OWED_OUTAGE_GAP_S,
    OWED_START_GRACE_S,
    START_RETRY_AFTER_S,
    STOP_CHECK_S,
    STOP_CHECK_TRIES,
    STOP_RETRY_S,
    UNHELD_CHECK_S,
    UNHELD_CHECK_TRIES,
)
from .decide import retries as decide

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)
#: The log levels `decide.owed_log_level` names.
_LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING}


class Retries(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    def _start_retry_limit(self) -> int:
        """How many times a window's start is sent again: once on a charger whose start button toggles (Webasto's
        start presses its stop first), else once per `START_RETRY_AFTER_S`."""
        return decide.start_retry_limit(
            toggle_buttons=getattr(self.adapter.path, "kind", None) == PATH_BUTTONS_TOGGLE, sequence=START_RETRY_AFTER_S
        )

    def _arm_start_retry(self) -> None:
        """A window's start is about to go out: decide it again later should the charger not charge
        (`START_RETRY_AFTER_S`). One sequence per start; one already running for this window is kept."""
        if self._shut_down or self._start_retry_since is not None or self.charging:
            return
        window_end = self._open_window_end()
        if window_end is None or self.top_off_until is not None:
            return
        self._start_retry_generation += 1
        self._start_retry_since = dt_util.utcnow()
        self._start_retry_window_end = window_end
        self._start_retry_count = 0
        self._start_retry_last = None
        self._schedule_start_retry()

    def _schedule_start_retry(self) -> None:
        """The next retry's appointment, or none once the last went out (the sequence stays, so this window's start
        is not retried afresh until something ends it)."""
        self._clear_start_retry_timer()
        if self._shut_down:
            return
        delay = decide.start_retry_delay_s(
            since=self._start_retry_since,
            count=self._start_retry_count,
            limit=self._start_retry_limit(),
            sequence=START_RETRY_AFTER_S,
            now=dt_util.utcnow(),
        )
        if delay is None:
            return
        self._start_retry_cancel = async_call_later(
            self.hass,
            delay,
            HassJob(self._async_start_retry_callback, "SpotNav window start retry", cancel_on_shutdown=True),
        )

    def _clear_start_retry_timer(self) -> None:
        cancel = self._start_retry_cancel
        self._start_retry_cancel = None
        if cancel is not None:
            cancel()

    def _cancel_start_retry(self) -> None:
        """No more retries of this window's start: it took, the window ended, the plan was replaced or dropped, the
        car left, a reason not to send it again holds, or this controller shuts down."""
        self._clear_start_retry_timer()
        if self._start_retry_since is not None:
            self._start_retry_generation += 1
        self._start_retry_since = None
        self._start_retry_window_end = None

    @callback
    def _async_start_retry_callback(self, _now: datetime) -> None:
        self._start_retry_cancel = None
        if self.hass.is_stopping:
            return  # Home Assistant's stop cancels no `async_call_later` timer: no start after load balancing shut down
        settle_left_s = self.phase_switch_settle_left_s()
        if settle_left_s > 0 and self._start_retry_since is not None:
            # A phase switch settles: the charger interrupts the charge itself, which is no start that did not take.
            # The retry is decided once it has settled.
            self._start_retry_cancel = async_call_later(
                self.hass,
                settle_left_s,
                HassJob(self._async_start_retry_callback, "SpotNav window start retry", cancel_on_shutdown=True),
            )
            return
        self._async_spawn(self._async_retry_window_start(), "the window start's retry")

    def _start_retry_refused(self, allowed: bool) -> str | None:
        """Why a window's start is not sent again now (the sequence ends), or `None`. The retry itself is the
        plug-in's start (`_plug_in_start_locked`), which checks the window, the target, the top-off, Auto's gate, who
        else owns the charger, the car ending it, the car being there, a Start on its way and load balancing again."""
        return decide.start_retry_refused(_StartRetryView(self, allowed))

    async def _async_retry_window_start(self) -> None:
        """Decide a window's start again, as a plug-in inside the window decides it, under the boundary's lock and
        this controller's. A start that raises counts as a retry and is logged; the next is armed either way."""
        generation = self._start_retry_generation
        try:
            async with self._automatic(AUTOMATIC_START) as allowed:
                if self._shut_down or self._start_retry_since is None or generation != self._start_retry_generation:
                    return
                refused = self._start_retry_refused(allowed)
                if refused is not None:
                    self._start_retry_last = {"at": dt_util.utcnow().isoformat(), "result": refused}
                    if refused == "not_ready":
                        # The charger's integration went away: the start is owed, and decided again once it is back
                        # while the window is open (`_owe`).
                        self._owe("the window's start")
                    if refused != "charging":
                        _LOGGER.debug(
                            "SpotNav charger %s: the window's start is not sent again (%s)", self.entry_id, refused
                        )
                    self._cancel_start_retry()
                    return
                self._start_retry_count += 1
                result = "not_sent"
                try:
                    if await self._plug_in_start_locked(trigger=core_events.TRIGGER_RETRY):
                        result = "sent"
                except Exception as err:  # noqa: BLE001 - counted, logged; the next retry decides again
                    result = "failed"
                    _LOGGER.warning(
                        "SpotNav charger %s: the window start's retry %s of %s failed: %s",
                        self.entry_id,
                        self._start_retry_count,
                        self._start_retry_limit(),
                        type(err).__name__,
                    )
                self._start_retry_last = {"at": dt_util.utcnow().isoformat(), "result": result}
        finally:
            if generation == self._start_retry_generation and self._start_retry_since is not None:
                self._schedule_start_retry()

    def _arm_unheld_check(self, *, again: bool = False) -> None:
        """Load balancing's stop went out while a window of the plan is open: look at the charge again in
        `UNHELD_CHECK_S`. A stop after it moves the look on; `again` keeps the count of looks that found a command on
        its way."""
        self._cancel_unheld_check(reset=not again)
        if self._shut_down or self._open_window_end() is None or self.top_off_until is not None:
            return
        self._unheld_check_cancel = async_call_later(
            self.hass,
            UNHELD_CHECK_S,
            HassJob(self._async_unheld_check_callback, "SpotNav unheld charge check", cancel_on_shutdown=True),
        )

    def _cancel_unheld_check(self, *, reset: bool = True) -> None:
        cancel = self._unheld_check_cancel
        self._unheld_check_cancel = None
        if reset:
            self._unheld_check_tries = 0
            self._unheld_check_relooked = False
        if cancel is not None:
            cancel()

    def _window_charge_unheld(self) -> bool | None:
        """Whether the plan's charge is off in an open window by a stop of ours, with nothing holding it back and
        nothing bringing it on: no balancing pause on record (the regulator resumes only that), no start's retry
        running, nobody's charge, and the plan still expecting it (`plan_expects_charge`: Auto not paused by a
        person's Stop or Start, nothing else owning the charger, the car not having ended it, the target not
        reached). Only with the car known plugged in and the charge control read off, and only while the stopped
        state is SpotNav's own (`_own_stop`): a charge seen since, or a person's stop, makes it somebody else's.
        `None` while a command of ours is on its way: nothing can be said yet."""
        return decide.window_charge_unheld(_UnheldView(self))

    @callback
    def _async_unheld_check_callback(self, _now: datetime) -> None:
        """`UNHELD_CHECK_S` after load balancing's stop: a charge of the plan that is off with no pause on record
        would wait for the next window's start, with room or without (the night of 2026-11-17). The window's start is
        decided again instead, as its retry decides it (`_async_retry_window_start`: every reason not to send it
        holds, and a start with no room for the charger's minimum is held back as the balancing pause the regulator
        resumes). One retry sequence per window, so at most `START_RETRY_AFTER_S` starts in it. Nothing once Home
        Assistant stops (its stop cancels no `async_call_later` timer)."""
        self._unheld_check_cancel = None
        if self.hass.is_stopping:
            return
        unheld = self._window_charge_unheld()
        window_end = self._open_window_end() if unheld else None
        step = decide.unheld_step(
            unheld,
            tries=self._unheld_check_tries,
            max_tries=UNHELD_CHECK_TRIES,
            own_stop=self._own_stop,
            control_observation=self._control_observation,
            relooked=self._unheld_check_relooked,
            window_end=window_end,
            restarted_window_end=self._unheld_restart_window_end,
        )
        self._unheld_check_tries = step.tries
        if step.action == "again":
            self._arm_unheld_check(again=True)
            return
        if step.action == "relook":
            # A slow charger still reads on after our pause: looked at once more.
            self._unheld_check_relooked = True
            self._arm_unheld_check(again=True)
            return
        if step.action == "nothing":
            return
        if step.action == "once_only":
            # Once per window: a charge that keeps being stopped waits for the regulator or the next window.
            _LOGGER.debug(
                "SpotNav charger %s: the window's start was already decided again once; not again", self.entry_id
            )
            return
        self._unheld_restart_window_end = window_end
        _LOGGER.warning(
            "SpotNav charger %s: load balancing stopped the plan's charge in an open window and nothing holds it "
            "back; the window's start is decided again",
            self.entry_id,
        )
        self._arm_start_retry()
        if self._start_retry_since is not None:
            # The first one now: the look itself was the wait.
            self._clear_start_retry_timer()
            self._async_spawn(self._async_retry_window_start(), "the window start's retry")

    def _arm_stop_retry(self) -> None:
        if self._stop_retry_cancel is None:
            self._stop_retry_cancel = async_call_later(
                self.hass,
                STOP_RETRY_S,
                HassJob(self._async_stop_retry_callback, "SpotNav stop retry", cancel_on_shutdown=True),
            )

    def _cancel_stop_retry(self) -> None:
        cancel = self._stop_retry_cancel
        self._stop_retry_cancel = None
        if cancel is not None:
            cancel()

    def _arm_stop_check(self, sent_at: datetime, what: str) -> None:
        """An automatic stop went out at `sent_at`: look at the charger again in `STOP_CHECK_S`."""
        self._cancel_stop_check()
        self._stop_check_sent_at = sent_at
        self._stop_check_what = what
        self._stop_check_cancel = async_call_later(
            self.hass,
            STOP_CHECK_S,
            HassJob(self._async_stop_check_callback, "SpotNav stop check", cancel_on_shutdown=True),
        )

    def _cancel_stop_check(self, *, reset: bool = False) -> None:
        cancel = self._stop_check_cancel
        self._stop_check_cancel = None
        self._stop_check_sent_at = None
        if reset:
            self._stop_check_tries = 0
        if cancel is not None:
            cancel()

    @callback
    def _async_stop_check_callback(self, _now: datetime) -> None:
        """`STOP_CHECK_S` after an automatic stop went out: a charge still running that was never seen off since, with
        no stop or start of ours after it, did not take the stop. The decision is taken again (`_async_retry_stop`: the
        plan re-armed as a restore arms it), at most `STOP_CHECK_TRIES` times while the charge is never seen off."""
        self._stop_check_cancel = None
        sent_at = self._stop_check_sent_at
        self._stop_check_sent_at = None
        check = decide.stop_check(
            check_sent_at=sent_at,
            stop_sent_at=self._stop_sent_at,
            shut_down=self._shut_down,
            charging=sent_at is not None and not self._shut_down and self.charging,
            start_sent_at=self._start_sent_at,
            tries=self._stop_check_tries,
            max_tries=STOP_CHECK_TRIES,
        )
        if check == "none":
            return
        what = self._stop_check_what
        if check == "given_up":
            _LOGGER.warning(
                "SpotNav charger %s: %s went out, but the charger still charges %ss later; it was decided again %s "
                "times, and is left to the next report or plan",
                self.entry_id,
                what,
                int(STOP_CHECK_S),
                STOP_CHECK_TRIES,
            )
            return
        self._stop_check_tries += 1
        _LOGGER.warning(
            "SpotNav charger %s: %s went out, but the charger still charges %ss later (it did not take the stop); "
            "it is decided again",
            self.entry_id,
            what,
            int(STOP_CHECK_S),
        )
        self._async_spawn(self._async_retry_stop(), "the stop's check")

    @callback
    def _async_stop_retry_callback(self, _now: datetime) -> None:
        self._stop_retry_cancel = None
        self._async_spawn(self._async_retry_stop(), "the stop's retry")

    async def _async_retry_stop(self) -> None:
        """Take an automatic stop's decision again, now: a person's Stop still holding the charger off, or the
        plan re-armed as a restore arms it (outside every window a charge of the plan's is stopped, a target
        reached is stopped, past the last window a plan charge that strays is stopped)."""
        person_hold = False
        if self._shut_down or self.hass.is_stopping:
            # Home Assistant's stop unloads no entry and does not cancel a timer armed with `async_call_later`: no
            # re-arm runs against integrations on their way down.
            return
        async with self._automatic(AUTOMATIC_STOP) as allowed:
            if not allowed or self._shut_down:
                return
            if self._held_off_by_person():
                person_hold = True
            elif self.plan is not None:
                await self._reschedule_locked()
        if person_hold:
            # Through the one gate of the stops under a person's Stop: the gap, one on its way at a time, the
            # give-up (`_observe_person_hold`), never a second stop beside one the gap's own timer sends.
            self._observe_person_hold_timer()

    def _charger_ready(self) -> bool:
        """Whether a start or a stop could reach the charger now and its charge control can be read: its
        integration has loaded the entities and services the command path uses (`ChargerAdapter.ready`)."""
        return self.adapter.ready() and self._control_observation is not None

    def _owe(self, what: str, *, current: bool = False) -> None:
        """An automatic decision's command (`what`) was not sent because the charger is not ready: it is owed.
        The charger is looked at every `OWED_CHECK_S`; once ready, the decision is taken again (`_async_settle_owed`),
        and after `OWED_GIVE_UP_S` it is given up on. Logged once per outage: a wait that begins within
        `OWED_OUTAGE_GAP_S` of the last one's end (a link that keeps dropping) is logged at debug level only. The log
        says whether the charger is offline (its integration has loaded its entities, which are unavailable: a
        warning, but info within `OWED_START_GRACE_S` of the controller's start) or its integration has not loaded yet
        (right after a restart: info). A wait told at info level is warned of only once it outlasts
        `OWED_NOT_LOADED_WARN_S`."""
        if current:
            self._owed_current = True
        else:
            self._owed_command = True
        if self._owed_since is not None or self._shut_down:
            return
        now = dt_util.utcnow()
        self._owed_since = now
        wait = decide.owed_wait(now=now, last_ended_at=self._owed_ended_at, gap_s=OWED_OUTAGE_GAP_S, waits=self._owed_waits)
        same_outage = wait.same_outage
        self._owed_waits = wait.waits
        offline = self.adapter.offline()
        why = (
            "the charger is offline (its entities are unavailable)"
            if offline
            else "the charger is not ready yet (its integration has not loaded)"
        )
        # An integration that has not loaded (right after a restart) loads within seconds, and an OCPP charger
        # offline within `OWED_START_GRACE_S` of the controller's start reconnects within a minute or so: told at
        # info level, and warned of only if it is still not ready `OWED_NOT_LOADED_WARN_S` later (`_owed_tick`).
        near_start = decide.owed_near_start(started_at=self._started_at, now=now, window_s=OWED_START_GRACE_S)
        level = _LEVELS[decide.owed_log_level(same_outage=same_outage, offline=offline, near_start=near_start)]
        entry_id = self.entry_id
        # Kept with this wait's watch, not on the controller: the warning still due for a wait told at info level.
        quiet: list[str] = (
            [
                f"SpotNav charger {entry_id}: {what} was not sent and the charger is still not ready after "
                f"{int(OWED_NOT_LOADED_WARN_S)} s ("
                + ("it is offline, its entities are unavailable" if offline else "its integration has not loaded")
                + "); it is decided again once it is"
            ]
            if level == logging.INFO
            else []
        )
        _LOGGER.log(
            level,
            "SpotNav charger %s: %s was not sent, %s; it is decided again once the charger is ready%s",
            entry_id,
            what,
            why,
            f" (wait {self._owed_waits} of this outage)" if same_outage else "",
        )

        @callback
        def tick(now: datetime) -> None:
            self._owed_tick(now, quiet)

        self._owed_cancel = async_track_time_interval(
            self.hass, tick, timedelta(seconds=OWED_CHECK_S), cancel_on_shutdown=True
        )

    def _cancel_owed(self) -> None:
        cancel = self._owed_cancel
        self._owed_cancel = None
        if self._owed_since is not None:
            self._owed_ended_at = dt_util.utcnow()
        self._owed_since = None
        self._owed_settling = False
        self._owed_command = False
        self._owed_current = False
        if cancel is not None:
            cancel()

    @property
    def commands_owed(self) -> bool:
        """Whether a command waits for the charger to become ready (`_owe`)."""
        return self._owed_command or self._owed_current

    @callback
    def _owed_tick(self, _now: datetime | None = None, quiet: list[str] | None = None) -> None:
        """Look at the charger once more for what is owed: a decision whose charger is ready now is taken again,
        a wait past `OWED_GIVE_UP_S` is given up on (a command owed while a window of the plan is open waits for the
        window's end)."""
        since = self._owed_since
        if since is None or self._shut_down or self._owed_settling:
            return
        ready = self.commands_owed and self._charger_ready()
        tick = decide.owed_tick(
            since=since,
            shut_down=self._shut_down,
            settling=self._owed_settling,
            owed_command=self._owed_command,
            owed_current=self._owed_current,
            ready=ready,
            current_ready=ready and self._owed_current and self.adapter.current_ready(),
            now=dt_util.utcnow(),
            give_up_s=OWED_GIVE_UP_S,
            window_open=self.plan is not None and self._open_window_end() is not None,
        )
        if tick.action == "cancel":
            # What was owed went out meanwhile (a later start wrote the current).
            self._cancel_owed()
            return
        if quiet and decide.owed_late_warning_due(
            ready=ready, since=since, now=dt_util.utcnow(), warn_s=OWED_NOT_LOADED_WARN_S
        ):
            # Told at info level when it began (`_owe`); still not ready, it is warned of once.
            _LOGGER.warning("%s", quiet.pop())
        if tick.action == "settle":
            self._owed_command = self._owed_command and not tick.command
            self._owed_settling = True
            self._async_spawn(self._async_settle_owed(tick.command, tick.current), "the owed command")
            return
        if tick.action == "give_up":
            self._cancel_owed()
            _LOGGER.warning(
                "SpotNav charger %s: the charger did not become ready within %s minutes; the command it was owed "
                "is given up",
                self.entry_id,
                int(OWED_GIVE_UP_S // 60),
            )

    async def _async_settle_owed(self, command: bool, current: bool) -> None:
        """The charger is ready: what was owed is decided again on the facts now, never replayed. A start or a
        stop through the plan's re-arm (a window open now starts, outside every window a charge is stopped, past
        the last one a stray plan charge), whichever holds now; a session's current is written as the request
        stands now, capped by what the site allows now, and only while a charge of ours runs."""
        try:
            async with self._automatic(AUTOMATIC_STOP):
                if self._shut_down:
                    return
                if command and self.plan is not None:
                    _LOGGER.info(
                        "SpotNav charger %s: the charger is ready; the plan's command is decided again", self.entry_id
                    )
                    await self._reschedule_locked()
                # A start just made wrote the current itself (and so cleared what was owed).
                current = current and self._owed_current
                self._owed_current = self._owed_current and not current
                amps = self._requested_current_a
                if decide.owed_current_written(
                    current=current,
                    amps=amps,
                    origin=self._owner_origin,
                    balancing_paused=self._balancing.paused,
                    can_set=current and self.adapter.capabilities.set_current,
                ):
                    assert amps is not None
                    await self._async_assign_current_outcome(amps, reason=WRITE_SESSION_START, capped=True)
                self._notify()
        finally:
            self._owed_settling = False
            if not self.commands_owed:
                self._cancel_owed()


class _StartRetryView:
    """The facts a window start's retry reads (`decide.StartRetryFacts`), each read from the controller only when the
    rule asks for it."""

    __slots__ = ("_allowed", "_controller")

    def __init__(self, controller: ChargerHost, allowed: bool) -> None:
        self._controller = controller
        self._allowed = allowed

    @property
    def allowed(self) -> bool:
        return self._allowed and self._controller._automatic_permitted(AUTOMATIC_START)

    @property
    def charging(self) -> bool:
        return self._controller.charging

    @property
    def window_end(self) -> datetime | None:
        return self._controller._open_window_end()

    @property
    def retry_window_end(self) -> datetime | None:
        return self._controller._start_retry_window_end

    @property
    def top_off(self) -> bool:
        return self._controller.top_off_until is not None

    @property
    def connected(self) -> bool | None:
        return self._controller.adapter.vehicle_connected()

    @property
    def held_by_charger(self) -> bool:
        return self._controller.adapter.held_by_charger()

    @property
    def charger_disabled(self) -> bool:
        return self._controller.charger_disabled

    @property
    def finished(self) -> bool:
        return self._controller.adapter.connection()[0] == CONNECTION_FINISHED

    @property
    def connector_status(self) -> str | None:
        return self._controller.charge_progress_facts().connector_status

    @property
    def balancing_paused(self) -> bool:
        return self._controller._balancing.paused

    @property
    def hold_blocked(self) -> bool:
        return self._controller._hold_blocked()

    @property
    def car_ended_holds(self) -> bool:
        return self._controller._car_ended_hold()[0]

    @property
    def control_on(self) -> bool:
        return self._controller._plan_start_in_effect

    @property
    def ready(self) -> bool:
        return self._controller.adapter.ready()


class _UnheldView:
    """The facts the look at a charge load balancing stopped reads (`decide.UnheldFacts`), each read from the
    controller only when the rule asks for it."""

    __slots__ = ("_controller",)

    def __init__(self, controller: ChargerHost) -> None:
        self._controller = controller

    @property
    def shut_down(self) -> bool:
        return self._controller._shut_down

    @property
    def plan(self) -> bool:
        return self._controller.plan is not None

    @property
    def top_off(self) -> bool:
        return self._controller.top_off_until is not None

    @property
    def window_open(self) -> bool:
        return self._controller._open_window_end() is not None

    @property
    def command_on_its_way(self) -> bool:
        controller = self._controller
        return bool(
            controller._stop_in_flight
            or controller._start_in_flight
            or controller.start_pending
            or controller._runner.session.pending
        )

    @property
    def balancing_paused(self) -> bool:
        return self._controller._runner.session.balancing_paused

    @property
    def start_retry_running(self) -> bool:
        return self._controller._start_retry_since is not None

    @property
    def own_stop(self) -> bool:
        return self._controller._own_stop

    @property
    def nobodys(self) -> bool:
        return self._controller._runner.session.owner == OWNER_NONE

    @property
    def control_observation(self) -> bool | None:
        return self._controller._control_observation

    @property
    def control_on(self) -> bool:
        return self._controller._control_on

    @property
    def connected(self) -> bool | None:
        return self._controller.adapter.vehicle_connected()

    @property
    def plan_expects_charge(self) -> bool:
        return self._controller.plan_expects_charge
