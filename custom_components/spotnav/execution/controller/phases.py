"""Phase switching for the sun (`phase_switching.py`): the option, the switch itself, the pause around a switch while
the car draws, its confirmation or give-up, and three phases set back before a charge that is not the sun's."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Literal, TYPE_CHECKING

from homeassistant.core import callback, HassJob
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from ...const import CONF_PHASE_SWITCHING, DEFAULT_MIN_CURRENT_A
from ...core import events as core_events
from ...planning.phases import charging_phases
from ...util import amps_at_floor
from ..chargers.base import IN_EFFECT_OUTCOMES, WRITE_SOLAR
from ..phase_switching import (
    CHARGER_SWITCHING_RECHECK_S,
    CONFIRM_S,
    PAUSE_POLL_S,
    PAUSE_S,
    PAUSE_START_RETRY_S,
)
from ..session_runner import CommandOutcome
from .const import EXECUTION_STOP_HELD_AT_FLOOR
from .decide import phases as decide
from .results import ChargingExecutionError

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class Phases(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    # ------------------------------------------------------------------ phase switching (`phase_switching.py`)

    @property
    def phase_switching_option(self) -> bool:
        """The charger's phase switching option (`CONF_PHASE_SWITCHING`), read from its entry each time, so the
        card's setting takes effect without a reload; the config it was set up with while the entry is gone."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return self._phase_switching_config
        return entry.data.get(CONF_PHASE_SWITCHING) is True

    @property
    def switched_phases(self) -> Literal[1] | None:
        """1 while the charger is forced to one phase by us (its read-back confirmed it), else `None`."""
        return self._phases.switched_phases

    @property
    def phase_switch_settling(self) -> bool:
        """Whether a phase switch settles (`phase_switching.SETTLE_S` after it was sent): the charge may show nothing
        meanwhile, and nothing reads that as the car ending it, a start that did not take or a phase it charges on. The
        charger's own report that it is switching (`PhaseSwitch.switching`) counts as a settle too."""
        return self._phases.settling(dt_util.utcnow()) or self._charger_switching_phases()

    def phase_switch_settle_left_s(self) -> float:
        """How long (seconds) the settle of a phase switch still runs, 0 when none does; while the charger reports that
        it is switching, at least `CHARGER_SWITCHING_RECHECK_S` (it is looked at again then)."""
        left = self._phases.settle_left_s(dt_util.utcnow())
        return decide.settle_left_s(
            left, charger_switching=self._charger_switching_phases(), recheck_s=CHARGER_SWITCHING_RECHECK_S
        )

    def _charger_switching_phases(self) -> bool:
        """The charger's own report that it switches, or that it waits out its minimum pause (go-e's `mcpd`, which
        follows a switch) within `PAUSE_AFTER_SWITCH_S` of a switch of ours: never the car ending the charge."""
        switch = self.adapter.phase_switch
        if switch is None:
            return False
        return switch.switching() or (switch.pausing() and self._phases.pause_is_switch(dt_util.utcnow()))

    @property
    def phase_switches_this_plug_in(self) -> int:
        """The phase switches the sun made in this plug-in (its budget's count)."""
        return self._phases.switches

    @property
    def last_phase_switch_at(self) -> datetime | None:
        """When the sun last switched this plug-in's phases, `None` when it did not."""
        return self._phases.last_switch_at

    def phase_switch_allowed(self) -> bool:
        """Whether the sun may switch this charger's phases now: its option is on, its integration can switch it, it
        is wired for three phases, the planned vehicle's onboard charger is not a one-phase one, and switching was not
        given up in this plug-in. Never while the sun is handed to the charger's own solar regulation, which sets its
        phases itself (a Peblar's Pure solar: its force single phase switch is the person's then)."""
        if self.own_solar_regulation:
            return False
        if not decide.may_switch(
            option=self.phase_switching_option,
            given_up=self._phases.given_up,
            has_switch=self.adapter.phase_switch is not None,
        ):
            return False
        phases = charging_phases(self.hass, self.entry_id)
        return decide.wired_for_switching(wiring=phases.wiring, vehicle=phases.vehicle)

    def _phases_read_back(self) -> int | None:
        switch = self.adapter.phase_switch
        return None if switch is None else switch.phases_now()

    def _phase_switching_kept(self) -> bool:
        """Whether anything about phases is looked at: the option on, or a switch of ours kept or on its way."""
        phases = self._phases
        return decide.switching_kept(
            option=self.phase_switching_option, switched_phases=phases.switched_phases, confirming=phases.confirming
        )

    def reconcile_phases(self) -> None:
        """Look at the charger's read-back: a switch on its way is confirmed or, past `CONFIRM_S`, given up; with none
        on its way the read-back wins over what is kept (a restart, a switch made by hand, a charger that forgot it at a
        reboot, as Lektrico's switch does), once a switch no longer settles. Nothing with the option off and no switch
        of ours."""
        if not self._phase_switching_kept():
            return
        read_back = self._phases_read_back()
        outcome = self._phases.confirm(read_back, dt_util.utcnow())
        if outcome == "confirmed":
            self._note_phase_switch("confirmed", read_back=read_back)
            self._cancel_phase_confirm()
            _LOGGER.debug(
                "SpotNav charger %s: the charger confirmed %s phase(s)", self.entry_id, read_back
            )
            self._save_memory_soon()
            self._notify()
        elif outcome == "given_up":
            self._phase_switch_given_up(read_back)
        elif not self.phase_switch_settling and self._phases.reconcile(read_back):
            self._note_phase_switch("reconciled", read_back=read_back)
            _LOGGER.info(
                "SpotNav charger %s: the charger reads %s phase(s), which is what it is reckoned on now",
                self.entry_id,
                read_back,
            )
            self._save_memory_soon()
            self._notify()

    def _phase_switch_given_up(self, read_back: int | None) -> None:
        """A switch the charger did not take: logged once per plug-in, counted in the diagnostics, nothing more (the
        person cannot act on it). The charge goes on, by the rules without switching, on what the read-back shows."""
        self._note_phase_switch("given_up", read_back=read_back)
        self._cancel_phase_confirm()
        if not self._phase_warned:
            self._phase_warned = True
            _LOGGER.warning(
                "SpotNav charger %s: the charger did not confirm a phase switch within %.0f s; phase switching is off "
                "for this plug-in, and the charge goes on on %s phase(s)",
                self.entry_id,
                CONFIRM_S,
                1 if read_back == 1 else 3,
            )
        self._save_memory_soon()
        self._notify()

    def _arm_phase_confirm(self) -> None:
        self._cancel_phase_confirm()
        self._phase_confirm_cancel = async_call_later(
            self.hass,
            CONFIRM_S,
            HassJob(self._phase_confirm_due, "SpotNav phase switch confirmation", cancel_on_shutdown=True),
        )

    def _cancel_phase_confirm(self) -> None:
        cancel = self._phase_confirm_cancel
        self._phase_confirm_cancel = None
        if cancel is not None:
            cancel()

    @callback
    def _phase_confirm_due(self, _now: datetime) -> None:
        """`CONFIRM_S` after a switch: confirmed by now, or given up."""
        self._phase_confirm_cancel = None
        if self._shut_down or self.hass.is_stopping or self._phases.confirming is None:
            # Home Assistant's stop cancels no `async_call_later` timer: nothing is decided on its way down.
            return
        read_back = self._phases_read_back()
        by = self._phases.confirm_by
        outcome = self._phases.confirm(read_back, max(dt_util.utcnow(), by) if by is not None else dt_util.utcnow())
        if outcome == "given_up":
            self._phase_switch_given_up(read_back)
        elif outcome == "confirmed":
            self._note_phase_switch("confirmed", read_back=read_back)
            self._save_memory_soon()
            self._notify()

    def _note_phase_switch(self, what: str, *, phases: int | None = None, read_back: int | None = None) -> None:
        day = self._debug_day
        if day is not None:
            day.note_phase_switch(what, phases=phases, read_back=read_back)

    def _new_phase_plug_in(self) -> None:
        """A plug-in or an unplug: the switch budget and a give-up start afresh (`PhaseSwitchState.new_plug_in`)."""
        if self._phases.switches or self._phases.given_up or self._phase_warned:
            self._phases.new_plug_in()
            self._phase_warned = False
            self._phase_restore_tried = False
            self._save_memory_soon()

    async def async_switch_phases(self, phases: Literal[1, 3], *, min_current_a: float, counted: bool = True) -> bool:
        """The sun's switch of the charge it runs, `counted` against the plug-in's budget, or the phases of the charge
        it is about to start (not counted: nothing is interrupted). Returns whether the switch went out."""
        async with self._lock:
            return await self._switch_phases_locked(phases, min_current_a=min_current_a, counted=counted)

    def take_phase_switch_deferred(self) -> bool:
        """Whether the last switch asked for waits, told once: the charge would have been paused around it, and the
        charger has no pause left in its budget now (Peblar's three in ten minutes). Nothing was sent or counted."""
        deferred = self._phase_switch_deferred
        self._phase_switch_deferred = False
        return deferred

    @property
    def phase_pause_running(self) -> bool:
        """Whether the charge is stopped around a phase switch (`PhaseSwitchState.pause_step`). The core holds it back
        as a balancing pause, but the pause's end starts it again, not a want of room: the status says nothing of load
        balancing for it (`SiteCapacityController.balancing_pause`)."""
        return self._phases.pause_running

    def _switch_pauses_charge(self) -> bool:
        """Whether a switch now is made with the charge stopped around it: the car draws (or the charger says it
        charges), and the charger does not interrupt the charge for a switch by itself (`PhaseSwitch.pauses_itself`)."""
        switch = self.adapter.phase_switch
        if switch is None or switch.pauses_itself or switch.start_only:
            return False
        return self.charging or self._car_drawing_now()

    def _pauses_left(self) -> int | None:
        """How many more stops the charger allows now (`StartStopPath.pauses_left`), `None` without such a budget."""
        path = self.adapter.path
        return None if path is None else path.pauses_left()

    async def _switch_phases_locked(self, phases: Literal[1, 3], *, min_current_a: float, counted: bool) -> bool:
        """The switch itself, with the operation lock held. Up to three phases while a charge runs, the minimum
        current is written first (a charger that jumped from one phase at its maximum to three), and the
        current asked for is lowered to it. A charger that interrupts the charge by itself for a switch gets the
        switch as it is; any other, while the car draws, gets the charge stopped first and started again a pause
        after the switch (`_begin_phase_pause_locked`), and with no pause left in its budget the switch waits
        (`take_phase_switch_deferred`). Then it settles and waits for its read-back (`CONFIRM_S`). A switch that does not
        go out is given up for the plug-in."""
        if self._shut_down:
            return False
        self._phase_switch_deferred = False
        now = dt_util.utcnow()
        if self._phases.pause_step is not None:
            if counted:
                # A pause around a switch runs (or its start again is tried again): the sun switches nothing else.
                return False
            # Three phases set back before a charge that is not the sun's: that charge takes the stopped one over.
            self._end_phase_pause(now, "pause_cancelled")
        paused = counted and self._switch_pauses_charge()
        if paused and self._pauses_left() == 0:
            self._defer_phase_switch(phases)
            return False
        if phases == 3 and (self._control_on or self.charging):
            floor = decide.three_phase_floor(
                min_current_a, floor_a=DEFAULT_MIN_CURRENT_A, requested_a=self._requested_current_a
            )
            amps = floor.amps
            self._requested_current_a = floor.requested
            outcome = await self._async_assign_current_outcome(amps, reason=WRITE_SOLAR)
            if outcome not in IN_EFFECT_OUTCOMES and self.adapter.capabilities.set_current:
                _LOGGER.debug(
                    "SpotNav charger %s: not switched to three phases, the minimum current did not go out first (%s)",
                    self.entry_id,
                    outcome,
                )
                if counted:
                    self._phases.counted_attempt(now)
                self._note_phase_switch("not_sent", phases=phases)
                await self._async_save_quietly()
                return False
        if paused:
            return await self._begin_phase_pause_locked(phases, now)
        result = await self.adapter.async_set_phases(phases)
        if not result.sent:
            if counted:
                self._phases.counted_attempt(now)
            self._phase_switch_not_sent(phases)
            await self._async_save_quietly()
            return False
        _LOGGER.info("SpotNav charger %s: switching to %s phase(s)", self.entry_id, phases)
        self._phase_switch_sent(phases, now, counted=counted)
        await self._async_save_quietly()
        self._notify()
        return True

    def _phase_switch_not_sent(self, phases: Literal[1, 3]) -> None:
        """A switch that did not go out: given up for the plug-in (once), with what the read-back shows."""
        read_back = self._phases_read_back()
        self._note_phase_switch("not_sent", phases=phases, read_back=read_back)
        if self._phases.given_up:
            # Already given up (three tried back once): no new give-up, only what the read-back shows.
            if self._phases.reconcile(read_back):
                self._note_phase_switch("reconciled", read_back=read_back)
        else:
            self._phases.give_up(read_back)
            self._phase_switch_given_up(read_back)

    def _phase_switch_sent(self, phases: Literal[1, 3], now: datetime, *, counted: bool) -> None:
        """A switch went out: it settles and waits for its read-back."""
        self._phases.sent(phases, now, counted=counted)
        self._note_phase_switch("sent", phases=phases)
        self._arm_phase_confirm()
        # A read-back that already shows it confirms it at once.
        self.reconcile_phases()

    def _defer_phase_switch(self, phases: Literal[1, 3]) -> None:
        """The charge would be paused around the switch, and the charger has no pause left in its budget: neither a
        switch under the car's current nor a stop that holds the car at the floor, the switch waits. The sun's next
        try comes no sooner than its spacing (`solar_surplus.MIN_BETWEEN_S`, longer than the budget's window)."""
        self._phase_switch_deferred = True
        self._note_phase_switch("deferred", phases=phases)
        _LOGGER.info(
            "SpotNav charger %s: the switch to %s phase(s) waits: the charger allows no more pauses just now",
            self.entry_id,
            phases,
        )

    # ------------------------------------------------------------------ the pause around a switch

    async def _begin_phase_pause_locked(self, phases: Literal[1, 3], now: datetime) -> bool:
        """Stop the charge for a switch, as load balancing pauses a charge (`BalancingPause`): the charge stays whose
        it was, and the core holds it back for the start again, which the pause's end gives (`_phase_pause_resume`),
        or load balancing's regulator once there is room. The switch goes out once the charger reads not charging
        (`_phase_pause_switch_locked`). A stop the charger answers by holding the charge at its floor (no pause left
        after all) is a switch that waits; one that fails is a switch not sent. Counted as one switch either way."""
        pause = core_events.BalancingPause(code="pause", was_on=self._control_on or self.start_pending)
        token = self._runner.begin(early=pause)
        outcome = CommandOutcome(False)
        self._balancing_stop_in_flight = True
        try:
            try:
                await self._stop_request_locked(balancing=True)
                outcome = self._core_stop_outcome(True)
            finally:
                self._runner.end(token, pause, outcome=outcome)
                self._balancing_stop_in_flight = False
        except ChargingExecutionError as err:
            if err.code == EXECUTION_STOP_HELD_AT_FLOOR:
                self._defer_phase_switch(phases)
                return False
            _LOGGER.warning(
                "SpotNav charger %s: the charge could not be stopped for a phase switch (%s); not switched",
                self.entry_id,
                err.code,
            )
            self._phases.counted_attempt(now)
            self._note_phase_switch("pause_stop_failed", phases=phases)
            await self._async_save_quietly()
            return False
        _LOGGER.info(
            "SpotNav charger %s: the charge is stopped to switch to %s phase(s); it starts again %.0f s after the switch",
            self.entry_id,
            phases,
            PAUSE_S,
        )
        self._phases.begin_pause(phases, now)
        self._note_phase_switch("pause_stopped", phases=phases)
        await self._async_save_quietly()
        self._notify()
        self._arm_phase_pause(0.0 if not self.charging else PAUSE_POLL_S)
        return True

    def _arm_phase_pause(self, delay_s: float) -> None:
        self._cancel_phase_pause()
        self._phase_pause_cancel = async_call_later(
            self.hass,
            max(0.0, delay_s),
            HassJob(self._phase_pause_due, "SpotNav phase switch pause", cancel_on_shutdown=True),
        )

    def _cancel_phase_pause(self) -> None:
        cancel = self._phase_pause_cancel
        self._phase_pause_cancel = None
        if cancel is not None:
            cancel()

    @callback
    def _phase_pause_due(self, _now: datetime) -> None:
        self._phase_pause_cancel = None
        if self._shut_down or self.hass.is_stopping or self._phases.pause_step is None:
            # Home Assistant's stop cancels no `async_call_later` timer: the stored pause is taken up at the restart.
            return
        self._async_spawn(self._async_phase_pause_step(), "the pause around a phase switch")

    async def _async_phase_pause_step(self) -> None:
        """The pause's next step: the switch once the charge reads stopped, then the start again."""
        if self._phases.pause_step == "stopping":
            async with self._lock:
                start_again = await self._phase_pause_switch_locked()
            if not start_again:
                return
        await self._phase_pause_resume()

    def _phase_pause_cancelled(self) -> bool:
        """Whether something else took the stopped charge over: a person's Stop or Start, an unplug, a window's end,
        the sun's stop, the charger started again (anything that ends what load balancing's memory holds back)."""
        return not self._balancing.paused or self.charging and self._phases.pause_step in ("pausing", "starting")

    async def _phase_pause_switch_locked(self) -> bool:
        """The switch, once the charger reads the charge stopped; with the operation lock held. Returns whether the
        charge is to be started again at once (the switch did not go out, or the stop was never seen)."""
        state = self._phases
        if self._shut_down or state.pause_step != "stopping":
            return False
        now = dt_util.utcnow()
        target = state.pause_phases
        if target is None or not self._balancing.paused:
            self._end_phase_pause(now, "pause_cancelled")
            return False
        if self.charging or self._car_drawing_now():
            if state.pause_until is not None and now < state.pause_until:
                self._arm_phase_pause(PAUSE_POLL_S)
                return False
            # Still charging: not switched under the car's current. The charge goes on as it is.
            _LOGGER.info(
                "SpotNav charger %s: the charge was not seen to stop for the phase switch; not switched", self.entry_id
            )
            self._note_phase_switch("pause_stop_not_seen", phases=target)
            return True
        result = await self.adapter.async_set_phases(target)
        if not result.sent:
            self._phase_switch_not_sent(target)
            return True
        _LOGGER.info(
            "SpotNav charger %s: switching to %s phase(s) with the charge stopped", self.entry_id, target
        )
        self._phase_switch_sent(target, now, counted=False)
        state.pause_after_switch(now)
        await self._async_save_quietly()
        self._notify()
        self._arm_phase_pause(PAUSE_S)
        return False

    def _end_phase_pause(self, now: datetime, what: str, *, resumed: bool = False) -> None:
        phases = self._phases.pause_phases
        self._cancel_phase_pause()
        self._phases.end_pause(now, resumed=resumed)
        self._note_phase_switch(what, phases=phases)
        self._save_memory_soon()
        self._notify()

    async def _phase_pause_resume(self) -> None:
        """The pause's end: the charge is started again, as load balancing's regulator gives back a charge it paused
        (`async_battery_probe_start`, through the core: never under a person's Stop or pause, and with the room the
        site has), at what it asks for. A start that does not take (no room yet, a command that failed, the core's
        refusal) is tried again every `PAUSE_START_RETRY_S`, whether or not load balancing's regulator runs, until it
        takes or the hold ends (a person's Stop or Start, an unplug, a window's end, the sun's stop). A start spends
        none of a Peblar's pauses. Nothing when something else took the charge over meanwhile, or load balancing
        stopped it too (its regulator gives it back once there is room)."""
        state = self._phases
        if self._shut_down or state.pause_step not in ("pausing", "starting"):
            return
        now = dt_util.utcnow()
        if state.pause_to_balancing:
            self._end_phase_pause(now, "pause_left_to_balancing")
            return
        if self._phase_pause_cancelled():
            self._end_phase_pause(now, "pause_cancelled" if state.pause_step == "pausing" else "pause_start_taken_over")
            return
        first = state.pause_step == "pausing"
        floor = self.min_current_a
        requested = self._requested_current_a
        # Up to three phases at the minimum, as the switch itself wrote it; down to one at what the sun asks for (no
        # more than it asked on three).
        wanted = floor if state.pause_phases == 3 or requested is None else max(floor, requested)
        amps = int(amps_at_floor(wanted, floor))
        # The first start settles from now: the car takes a moment to draw again.
        state.starting(now, first=first)
        if first:
            self._note_phase_switch("pause_ended", phases=state.pause_phases)
        started = await self.async_battery_probe_start(amps, capped=True)
        if self._shut_down or state.pause_step != "starting":
            return
        if started:
            self._end_phase_pause(dt_util.utcnow(), "pause_resumed")
            return
        if first:
            self._note_phase_switch("pause_resume_refused", phases=state.pause_phases)
            _LOGGER.info(
                "SpotNav charger %s: the charge was not started again after the phase switch; tried again every "
                "%.0f s while it is held back",
                self.entry_id,
                PAUSE_START_RETRY_S,
            )
        self._save_memory_soon()
        self._arm_phase_pause(PAUSE_START_RETRY_S)

    def _restore_phase_pause(self) -> None:
        """A restart in the middle of a pause around a switch: the charge is started again at the pause's end
        (`PhaseSwitchState.restored_pause`), never left stopped."""
        wait_s = self._phases.restored_pause(dt_util.utcnow())
        if wait_s is not None:
            self._note_phase_switch("pause_restored", phases=self._phases.pause_phases)
            self._arm_phase_pause(wait_s)

    def phase_pause_meets_balancing_stop(self) -> None:
        """Load balancing stops the charge while a pause around a switch runs: its regulator gives the charge back once
        there is room, not the pause's end."""
        if self._phases.pause_step is not None and not self._phases.pause_to_balancing:
            self._phases.pause_to_balancing = True
            self._note_phase_switch("pause_met_balancing_stop", phases=self._phases.pause_phases)

    async def _restore_three_phases_locked(self) -> None:
        """Before a start or a take-over that is not the sun's (a plan window, a person's Start, a top-off, the car's
        minimum charge level, Hybrid's grid part), and before any start once phase switching was turned off: a charger forced to one phase by us (our record, a switch to one on its
        way, or a give-up whose read-back showed one) is set back to three, the minimum current first, not counted
        against the budget. After a give-up it is tried once in the plug-in; whether it is sent or confirmed or not, the
        start goes ahead. A charger we never switched is never touched."""
        phases = self._phases
        forced = phases.switched_phases == 1 or phases.confirming == 1
        switch = self.adapter.phase_switch if forced else None
        restore = decide.three_phase_restore(
            switched_phases=phases.switched_phases,
            confirming=phases.confirming,
            has_switch=switch is not None,
            start_only_mid_charge=switch is not None
            and switch.start_only
            and (self.charging or self.adapter.charging_observation() is None or self._car_drawing() is True),
            given_up=phases.given_up,
            restore_tried=self._phase_restore_tried,
        )
        if restore.action == "none":
            return
        if restore.action == "later":
            # Never mid-charge (Easee, NRGkick, Wattpilot), nor while a charge may run unseen (a status that cannot be
            # read, the car drawing with the control off): the charge goes on as it is, and the next start sets three
            # phases back.
            _LOGGER.debug(
                "SpotNav charger %s: three phases are set back at the next start, not while it charges", self.entry_id
            )
            return
        if restore.tried:
            self._phase_restore_tried = True
        _LOGGER.info("SpotNav charger %s: back to three phases before a charge that is not the sun's", self.entry_id)
        if not await self._switch_phases_locked(3, min_current_a=DEFAULT_MIN_CURRENT_A, counted=False):
            _LOGGER.info(
                "SpotNav charger %s: three phases could not be set back; the charge starts on what the charger is on",
                self.entry_id,
            )
