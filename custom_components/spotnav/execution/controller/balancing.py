"""Load balancing's side of the charger: its pause and the charge it holds back, the regulator's write and the stop
when the fuse needs one (`async_apply_regulated_current`), and the current put back when active control is turned
off."""

from __future__ import annotations

import asyncio
import math
import logging
from datetime import datetime
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

from ...const import CURRENT_CONTROL_POWER, DEFAULT_MIN_CURRENT_A
from ...util import amps_at_floor
from ..chargers.base import (
    ASSIGN_NO_TARGET,
    ASSIGN_UNCONFIRMED,
    ASSIGN_UNSUPPORTED,
    STOP_HELD_AT_FLOOR,
    WRITE_LOWER_AGAIN,
    WRITE_REGULATOR,
    WRITE_RESTORE,
)
from ..chargers.ocpp import assigned_amps_for_connector, OcppAssignedCurrent
from ...core import events as core_events
from ...core.ownership import safety_resume_gap_s
from ..session_runner import CommandOutcome
from .const import (
    ASSUMED_CURRENT_A,
    EXECUTION_STOP_HELD_AT_FLOOR,
    PRESENT_READ_TIMEOUT_S,
    REGULATED_FLOORED,
    REGULATED_HELD,
    REGULATED_SHUT_DOWN,
    REGULATED_STOPPED,
)
from .decide import balancing as decide
from .results import ChargingExecutionError, CurrentRestore, RegulatedWrite, ResolvedCurrent
from .values import _safe_float

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class Balancing(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    @property
    def rate_limited_stop_at(self) -> datetime | None:
        """When load balancing last stopped the charge because this charger would not take a lower current yet."""
        return self._rate_limited_stop_at

    def resolve_current(self) -> ResolvedCurrent:
        """The best available answer to "what current will this charger use": the last amps
        SpotNav requested if known, else the current-limit entity's usable live setpoint, else
        unknown. See `ResolvedCurrent` for why `source` must be kept.
        """
        if self._requested_current_a is not None:
            return ResolvedCurrent(self._requested_current_a, "requested")
        setpoint = self._current_limit_entity_value()
        if setpoint is not None:
            return ResolvedCurrent(setpoint, "setpoint")
        return ResolvedCurrent(None, "unknown")

    def balancing_current(self) -> ResolvedCurrent:
        """What load balancing reckons this charger asks for (`resolve_current`), never unknown while it charges.

        A charge running with no current on record and no usable setpoint (a charge the charger began by itself, or one
        whose record a restart lost) would leave the regulator nothing to work from (`requested_current_unknown`), and
        the charge would run unregulated at whatever the charger was last given. It is reckoned instead at the charging
        current the person set, else the plan's, else `ASSUMED_CURRENT_A` capped by the current-limit entity's maximum:
        the regulator then lowers it to what the fuse allows, as any charge. Said once per charge. Not a request: the
        hand-back (`async_restore_current`) still reads `resolve_current`."""
        resolved = self.resolve_current()
        if resolved.amps is not None or not self.charging:
            self._assumed_told = False
            return resolved
        setting_amps = self._setting_amps()
        maximum = None
        if self.current_limit:
            state = self.hass.states.get(self.current_limit)
            maximum = None if state is None else _safe_float(state.attributes.get("max"))
        assumed = decide.assumed_balancing_current(
            setting_amps=setting_amps,
            plan_amps=None if self.plan is None else self.plan.amps,
            assumed_a=ASSUMED_CURRENT_A,
            limit_max_a=maximum,
            floor_a=DEFAULT_MIN_CURRENT_A,
        )
        amps, why = assumed.amps, assumed.why
        if not self._assumed_told:
            self._assumed_told = True
            _LOGGER.info(
                "SpotNav charger %s: a charge runs with no current on record; load balancing reckons it at %s A (%s), "
                "so it is regulated",
                self.entry_id,
                amps,
                why,
            )
        return ResolvedCurrent(amps, "assumed")

    @property
    def stop_settling(self) -> bool:
        """Whether a stop of ours is on its way and the charger has not been seen to start again since
        (`_stop_settling`): a charger still reporting the charge meanwhile is that stop not answered yet."""
        return self._stop_settling()

    @property
    def start_held_by_balancing(self) -> bool:
        """Whether the last start was held back by load balancing for want of room below the floor (it waits for
        the regulator's resume), read where that start returned `False`: the start's own outcome, not the memory."""
        return self._start_held_back

    @property
    def start_held_unwritten(self) -> bool:
        """Whether the last start was held back because its current could not be written and the charger carries more
        than the site allows (`_hold_start_unlimited`), read where that start returned `False`."""
        return self._start_held_back and self._start_unwritten

    @property
    def paused_by_balancing(self) -> bool:
        """Whether the charger is stopped because load balancing paused it, and nothing has stopped
        or started it since (a person's Stop, a window's end, a target stop all clear it). A charger that pause put
        at rest in its own solar mode may charge on the surplus there: the charge held back still waits, and the
        regulator gives it back when there is room."""
        return self._balancing.paused and (not self.charging or self.resting)

    @property
    def safety_gap_running(self) -> bool:
        """Whether the charge load balancing holds back was stopped for safety less than its gap ago
        (`safety_resume_gap_s`, growing with each safety stop of the plug-in): the core refuses its resume until then,
        so the regulator does not ask, nor does the battery probe (one refused resume per pass otherwise). A stop
        stamped further in the future than its gap (the clock stepped back by more) is re-stamped now and kept
        (`SessionRunner.observe_clock`): the charge is held one gap from the step, not until the clock is back."""
        self._runner.observe_clock()
        session = self._runner.session
        return decide.safety_gap_running(
            held_for_safety=session.held_for_safety,
            safety_stopped_at=session.safety_stopped_at,
            now=dt_util.utcnow(),
            gap_s=safety_resume_gap_s(session),
        )

    @property
    def balancing_stop_on_its_way(self) -> bool:
        """Whether load balancing's stop is on its way (`_regulated_stop`, from its decision to its result). The core
        holds the charge back only once that result comes, so a look at the charge in between (the charger already
        reads off) must take it for balancing's pause, as after the result."""
        return self._balancing_stop_in_flight

    @property
    def paused_charge_origin(self) -> str | None:
        """What the charge load balancing holds back was (`manual` for a person's), or `None`."""
        return None if self._balancing.charge is None else self._balancing.charge[0]

    @property
    def balancing_holds_charge(self) -> bool:
        """Whether load balancing holds a charge back (paused for the fuse), whoever's it was: its regulator gives it
        back once there is room, so nothing else starts the charger meanwhile (the minimum charge level)."""
        return self._balancing.paused

    def balancing_holds(self, origin: str) -> bool:
        """Whether load balancing holds a charge of `origin` back, to give it back when there is room."""
        return self._balancing.paused and self._balancing.charge is not None and self._balancing.charge[0] == origin

    def forget_balancing_pause(self) -> None:
        """The wish to charge is gone (Auto paused by a person, say): balancing's pause is not a charge
        to resume any more, and whose charge it was goes with it. Fed to the core (`BalancingDropped`)."""
        if not self._balancing.paused:
            return
        self._runner.feed(core_events.BalancingDropped())
        self._save_memory_soon()

    async def async_apply_regulated_current(
        self, amps: int, *, must_lower: bool, fits_a: float | None = None
    ) -> RegulatedWrite:
        """The regulator's one write to this charger, through the same `_assign_lock`.

        The write goes through the platform's policy and can be refused; a refusal is then judged against
        the fuse:

        * a proposal below the charger's floor (`min_current_a`, 6 A on AC) is a pause: the charge is stopped
          (OCPP keeps its old behaviour of sending nothing);
        * a refusal when `must_lower` (an overload, or a reduction in the protection band) and the
          proposal is below what the charger is set to, or what it is set to is unknown: the charge
          is **stopped**, since nothing slower than a stop can be trusted to protect the fuse; unless what it is
          set to fits the fuse (`fits_a`, given by the site for a lowering into a rate-limited charger's write
          margin, with the fuse's own margin kept, and for an overload's lowering within the fuse's rating for one
          write interval at most): that lowering holds and is tried again. Known means
          read from the charger now (`_async_known_carried_a`, a few seconds at most); the request on record and
          the last write are not what the charger carries after a reboot of its own. A refusal that already says
          the charger cannot be read (`decide.balancing.UNREADABLE_OUTCOMES`) stops without reading again;
        * on a path whose write cannot tell accepted from rejected (`confirms_must_lower`: OCPP's
          `ChangeConfiguration`), a `must_lower` write is read back, within a few seconds, and a value
          not confirmed counts as a refusal, so it is stopped as above;
        * a `must_lower` write asked for again, of a value already sent that the charger does not report (it reports
          none, or a higher one), is sent again once, and the charge is **stopped** when that does not help
          (`CurrentPath.lowering_doubt`);
        * any other refusal just holds; the damper's state is kept at what is really on the
          charger and the next pass tries again.

        A stop is never refused by a write policy. It takes the operation lock, so it cannot land
        inside a plan replacement; the write itself does not (see below). A stop the charger answers by
        holding the charge at its 6 A floor instead of pausing it is `held_at_floor`, never `stopped`.
        """
        if self._shut_down:
            return RegulatedWrite(REGULATED_HELD, REGULATED_SHUT_DOWN, False)
        if decide.below_floor(amps, self.running_min_current_a):
            # Below the floor no valid pilot current exists, for OCPP as for any charger: the only
            # way to give the car less is to stop it (OCPP sends nothing for such a value). A DC charger's floor
            # while it charges may be its running minimum (`running_min_current_a`).
            # Only a pause the fuse asks for (`must_lower`, an overload) must end the draw whatever it costs: on a
            # charger that has learnt to rest, any other pause (the import target's) rests it in its own solar mode.
            return await self._regulated_stop("pause", overload=must_lower)
        # Never under the operation lock: a must-lower write waits for no Start or Stop on its way (a slow cloud
        # command). What it must not do is lift a pause, so the state is read again, with no wait in between,
        # right before the send (`_assign_current_locked`; Easee also between its two sends).
        confirm = must_lower and self.adapter.current.confirms_must_lower
        doubt = self.adapter.current.lowering_doubt(int(amps)) if must_lower else "trust"
        if doubt == "refused" and not self._stop_in_flight:
            # Sent twice, and still asked for while the charger shows nothing of it: what was last sent, or is
            # reported, is no reason to hold (`refused_lowering`).
            return await self._regulated_stop("safety_stop", cause=ASSIGN_UNCONFIRMED)
        reason = WRITE_LOWER_AGAIN if doubt == "again" else WRITE_REGULATOR
        outcome = await self._async_assign_current_outcome(amps, reason=reason, verify=confirm)
        judged = decide.judge_regulated_write(outcome, must_lower=must_lower, confirm=confirm)
        if judged.answer is not None:
            return judged.answer
        applied = await self._async_known_carried_a() if judged.read_carried else None
        refused = decide.refused_lowering(
            amps,
            applied,
            outcome=outcome,
            power_control=self.current_control == CURRENT_CONTROL_POWER,
            fits_a=fits_a,
        )
        if not refused.stop:
            # Already at or below what the fuse needs, or within what it allows (`fits_a`): nothing to lower now.
            return RegulatedWrite(REGULATED_HELD, outcome, False)
        if refused.rate_limited:
            # Load balancing keeps room free with this charger's writes for some days (`rate_limited_stop_at`,
            # `regulator.RATE_LIMIT_MARGIN_DAYS`), counted again from each such stop.
            self._rate_limited_stop_at = dt_util.utcnow()
            self._async_spawn(self._async_save_quietly(), "saving the charger's rate-limited stop")
        stopped = await self._regulated_stop("safety_stop", cause=outcome)
        if refused.note_interval_stop and stopped.stop_sent:
            # A DC charger's limit is written at most every 10 s: a must-lower inside it stops the charge (the
            # fail-safe), counted for the tester's report once per stop sent, not per pass that met it on its way.
            note = getattr(self.adapter.current, "note_interval_stop", None)
            if callable(note):
                note()
        return stopped

    def reports_lowering(self, amps: float) -> bool:
        """Whether the charger itself shows a lowering to `amps` as taken (`CurrentPath.reports_lowering`)."""
        return self.adapter.current.reports_lowering(int(math.floor(amps + 1e-9)))

    async def async_carried_a(self) -> float | None:
        """The highest current the charger may carry now, read from it (`_async_known_carried_a`: a few seconds at
        most); `None` when it cannot say. For the site, where it has nothing on record of its own (a restart)."""
        return await self._async_known_carried_a()

    async def async_stop_refused_lowering(self, cause: str) -> RegulatedWrite:
        """Stop the charge as a refused lowering the fuse needs is stopped (`safety_stop`), on the site's word: it
        sees what this charger's write path cannot. A lowering the charger reports as taken while the car goes on
        drawing above it, with the site still over the limit; or a charger whose own reading cannot be used, at its
        minimum with the site still over. `cause` names which, for the log. The core holds the charge back for the
        regulator's resume, as after any safety stop."""
        if self._shut_down:
            return RegulatedWrite(REGULATED_HELD, REGULATED_SHUT_DOWN, False)
        return await self._regulated_stop("safety_stop", cause=cause)

    async def _async_known_carried_a(self) -> float | None:
        """The highest current the charger may carry, for a refused lowering the fuse needs; `None` when unknown.

        Only what the charger itself reports counts (`CurrentPath.async_present_a`): neither the request on record
        nor what SpotNav last wrote stands in for it, since a charger back on its own setting (a reboot, a restart of
        ours with nothing written yet) carries neither. A write of ours the charger has not reported yet may still
        land, so the last accepted write is counted as well. Unknown, a read that fails, or one that does not answer
        within `PRESENT_READ_TIMEOUT_S` (OCPP's is a service call), is a stop."""
        current = self.adapter.current
        try:
            async with asyncio.timeout(PRESENT_READ_TIMEOUT_S):
                present = await current.async_present_a()
        except Exception:  # noqa: BLE001 - a read that fails is a setpoint not known: the fuse gets the stop
            _LOGGER.debug("SpotNav charger %s: reading what the charger carries failed", self.entry_id, exc_info=True)
            return None
        return decide.carried_a(present, current.last_written_a)

    def _log_regulated_stop(self, code: str, cause: str | None) -> None:
        """Say once that load balancing stops the charge, under the operation lock. Several passes of the regulator
        (and a failed battery probe's own stop) may each ask for the same pause before the charger is seen off: a
        pause while balancing already holds the charge is that pause again, and only a debug line. A pause is load
        balancing doing its work (info); a safety stop, a current the charger would not take, is a warning."""
        told = decide.regulated_stop_told(
            code, cause, paused=self._balancing.paused, power_control=self.current_control == CURRENT_CONTROL_POWER
        )
        if told == "already_paused":
            _LOGGER.debug("SpotNav charger %s: load balancing already holds the charge paused", self.entry_id)
            return
        if told == "pause":
            _LOGGER.info(
                "SpotNav charger %s: pausing the charge; load balancing leaves less than the charger's minimum current",
                self.entry_id,
            )
            return
        if told == "dc_interval":
            _LOGGER.info("SpotNav charger %s: DC charger stopped to protect the fuse (write interval)", self.entry_id)
            return
        _LOGGER.warning(
            "SpotNav charger %s: stopping the charge (%s%s); the current cannot be lowered in time",
            self.entry_id,
            code,
            "" if cause is None else f": {cause}",
        )

    async def _regulated_stop(
        self, code: str, *, cause: str | None = None, overload: bool = True
    ) -> RegulatedWrite:
        """Load balancing's stop. `overload`: the fuse asks for it, as every safety stop does and a pause for an
        overload: it selects the charger's stop also where the charger has learnt to rest in its own solar mode
        (`_stop_locked`'s `hard`), since that mode may still import (a zappi's Minimum Green Level below 100 %)."""
        if self._shut_down:
            return RegulatedWrite(REGULATED_HELD, REGULATED_SHUT_DOWN, False)
        try:
            async with self._lock:
                if self._shut_down:
                    # Shut down while this stop waited for the lock: nothing more goes to the charger.
                    return RegulatedWrite(REGULATED_HELD, REGULATED_SHUT_DOWN, False)
                if code != "pause" and self._safety_stop_settling():
                    # A stop of ours is on its way and the charger has not shown it yet: the regulator's next pass is
                    # that stop again. Sent again it meets an ended transaction, which the charger rejects
                    # (`SAFETY_STOP_RESEND_S`); one it has not taken by then is sent again.
                    _LOGGER.debug("SpotNav charger %s: a safety stop is already on its way; not sent again", self.entry_id)
                    return RegulatedWrite(REGULATED_STOPPED, code, False, stop_sent=False)
                self._log_regulated_stop(code, cause)
                # A charge stopped around a phase switch is load balancing's to give back from now on.
                self.phase_pause_meets_balancing_stop()
                # Only a charge that was running can be one balancing interrupted; a pause written to a charger
                # somebody already stopped must not make it look wanted. Read under the operation lock: a person's
                # Stop that lands first is never remembered as a charge to resume. Decided before the stop goes out
                # (its facts are known now): a report of the charger off that lands while the stop is on its way is
                # decided after it, so the core holds back the charge it paused, not the nobody's charge that report
                # leaves. The stop itself never waits for the core: the fuse needs it whatever the core decides.
                # A start of ours the charger has not answered is a charge on its way: the pause stops it
                # (`_stop_locked`), and holds it back as it would a running one, so the resume gives it back.
                pause = core_events.BalancingPause(
                    code=code, was_on=self._control_on or self.start_pending
                )
                token = self._runner.begin(early=pause)
                outcome = CommandOutcome(False)
                stop_sent_before = self._stop_sent_at
                self._balancing_stop_in_flight = True
                try:
                    # A balancing stop: a top-off running past the last window goes on, paused like any charge.
                    # A safety stop is never taken for a pause on its way (`_stop_settling`): the fuse needs it now.
                    await self._stop_request_locked(balancing=True, urgent=code != "pause", hard=overload)
                    outcome = self._core_stop_outcome(True)
                finally:
                    self._runner.end(token, pause, outcome=outcome)
                    self._balancing_stop_in_flight = False
                stop_sent = self._stop_sent_at is not None and self._stop_sent_at != stop_sent_before
                if stop_sent and code != "pause":
                    self._safety_stop_since = self._stop_settle_since
                if overload and stop_sent:
                    # What the charger drew was too much for the fuse: its own solar mode, where it draws what it
                    # likes, comes back only with room for all of it (`_start_command_locked`).
                    self._overload_stopped = True
                # Saved soon once decided: the core's session keeps the balancing pause, and the record that the stop
                # was for an overload, so neither is lost to a restart before the regulator's resume.
                self._save_memory_soon()
                # Looked at again later: a charge this paused in an open window is either held back for the
                # regulator's resume or started again by its window. Never after a safety stop: the core holds a
                # person's, the plan's or a top-off's charge back for the regulator's resume, no sooner than its
                # gap, and starting any other again would cycle the charger against the fuse.
                if code == "pause":
                    self._arm_unheld_check()
                else:
                    self._cancel_unheld_check()
        except ChargingExecutionError as err:
            if err.code == EXECUTION_STOP_HELD_AT_FLOOR:
                # Not paused: the charge runs on at the floor, which is what load balancing must count.
                return RegulatedWrite(REGULATED_FLOORED, STOP_HELD_AT_FLOOR, False)
            _LOGGER.exception("SpotNav charger %s: the safety stop failed", self.entry_id)
            return RegulatedWrite(REGULATED_HELD, "stop_failed", False)
        except Exception:  # noqa: BLE001 - reported, and the next pass tries again
            _LOGGER.exception("SpotNav charger %s: the safety stop failed", self.entry_id)
            return RegulatedWrite(REGULATED_HELD, "stop_failed", False)
        return RegulatedWrite(REGULATED_STOPPED, code, False, stop_sent=stop_sent)

    async def async_restore_current(self, *, lowered_by_balancing: bool) -> CurrentRestore:
        """Put this charger back on its authoritative current, and say truthfully how it went.

        Only called by the off transition of active load balancing. Same operation lock as every public
        entry point; its one write goes through `_async_assign_current_outcome` under `_assign_lock`.

        The authoritative current is `resolve_current()` (what SpotNav last asked for, else the validated
        setpoint). What the charger is really at is read from the charger, never assumed from what the
        regulator remembers (a restart forgets it; the charger does not).

        * the charger already carries it: `not_needed`;
        * it carries something higher and balancing never wrote to it: `not_needed`, not ours to change;
        * otherwise it is written and read back; a write the charger carries (`assigned`, or `unchanged`: it already
          did) is `restored`, on OCPP as on an adapter. A refused or unconfirmed write is `failed` with a stable code.
        """
        async with self._lock:
            return await self._restore_current_locked(lowered_by_balancing=lowered_by_balancing)

    async def _restore_current_locked(self, *, lowered_by_balancing: bool) -> CurrentRestore:
        """The restore itself. Runs with the operation lock held."""
        target = self.resolve_current().amps
        if not self.adapter.is_ocpp:
            return await self._restore_adapter_current_locked(
                target, lowered_by_balancing=lowered_by_balancing
            )
        if self.ocpp_target is None:
            return decide.restore_unavailable(
                ASSIGN_NO_TARGET, target=target, lowered_by_balancing=lowered_by_balancing
            )
        read = await self._async_read_assigned_current()
        actual = None if read is None else assigned_amps_for_connector(read[2], read[1])
        answer = decide.restore_before_write(target=target, actual=actual, lowered_by_balancing=lowered_by_balancing)
        if answer is not None:
            return answer
        assert target is not None  # `restore_before_write` answers whenever there is no target
        outcome = await self._async_assign_current_outcome(amps_at_floor(target, self.min_current_a), verify=True)
        return decide.restore_after_write(outcome, actual=actual, target=target)

    async def _restore_adapter_current_locked(
        self, target: int | None, *, lowered_by_balancing: bool
    ) -> CurrentRestore:
        """The restore for a charger whose current is not OCPP's: same outcomes, read from the
        adapter's own setpoint. A rate-limited or refused write is `failed` with its code.
        """
        if not self.adapter.capabilities.set_current:
            return decide.restore_unavailable(
                ASSIGN_UNSUPPORTED, target=target, lowered_by_balancing=lowered_by_balancing
            )
        actual = self.adapter.current.setpoint_a()
        answer = decide.restore_before_write(target=target, actual=actual, lowered_by_balancing=lowered_by_balancing)
        if answer is not None:
            return answer
        assert target is not None  # `restore_before_write` answers whenever there is no target
        outcome = await self._async_assign_current_outcome(
            amps_at_floor(target, self.min_current_a), verify=True, reason=WRITE_RESTORE
        )
        return decide.restore_after_write(outcome, actual=actual, target=target)

    async def _async_read_assigned_current(self) -> tuple[str, int, str] | None:
        """Read the charger's `AssignedCurrent` slot (OCPP only)."""
        current = self.adapter.current
        if not isinstance(current, OcppAssignedCurrent):
            return None
        return await current.async_read_assigned_current()
