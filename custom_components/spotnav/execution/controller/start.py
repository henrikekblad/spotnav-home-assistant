"""The start: a person's, a window's, the sun's or load balancing's resume (`_start_command_locked`), capped by what
the site allows, held back for want of room, a DC charger's power limit first."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from typing import Any, cast, TYPE_CHECKING

from homeassistant.util import dt as dt_util

from ...const import CURRENT_CONTROL_CHANGE_CONFIGURATION, CURRENT_CONTROL_POWER, DEFAULT_MIN_CURRENT_A
from ...util import amps_at_floor
from ..charger_connection import FINISHED as CONNECTION_FINISHED
from ..chargers.sigenergy import EVDC_START_MARGIN_A
from ..chargers.base import (
    ASSIGN_RATE_LIMITED,
    ASSIGN_TARGET_UNAVAILABLE,
    ASSIGN_UNCHANGED,
    ASSIGN_WRITE_FAILED,
    IN_EFFECT_OUTCOMES,
    MODE_STOP,
    WRITE_SESSION_START,
)
from ..target_stop import LAPSE_CHARGE_STARTED
from ...core import events as core_events
from ...core.ownership import SENT_START
from ..session_runner import CommandOutcome
from .const import AUTOMATIC_BALANCING_RESUME, START_CAUSE_TTL_S, START_WRITE_NOT_TAKEN
from .decide import stop_exit
from .values import power_start_retry_sleep

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class Start(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    async def async_start(
        self, amps: int | None = None, *, manual: bool = False, cause: str | None = None
    ) -> bool:
        """Start charging: a window opening, a manual button, or a webhook `start` action.
        Takes the operation lock and delegates to `_start_locked`. `False` when the start command
        was not executed (the charge control is unavailable), so no caller may claim a start.
        `cause` is who asked, for the charge session record (`START_CAUSE_*`); a manual start says so.
        """
        async with self._lock:
            if self._runner.depth:
                # Inside a feed of the execution boundary's (a person's Start, the sun's): that feed is the event.
                return await self._start_locked(amps, manual=manual, cause=cause)
            # Decided where it begins (its facts are known up front), as a person's Start through the boundary is: what
            # the car ended is a person's to overrule before the command goes out, and
            # while the command is on its way the core knows a start of its own awaits its result, so nothing takes
            # the charge the charger begins meanwhile for one it began by itself (the sun's take-over).
            token = self._runner.begin(early=core_events.DirectStart(manual=manual, cause=cause))
            outcome = CommandOutcome(False)
            try:
                executed = await self._start_locked(amps, manual=manual, cause=cause)
                outcome = self._core_start_outcome(executed)
                return executed
            finally:
                self._runner.end(
                    token, core_events.DirectStart(manual=manual, cause=cause), outcome=outcome
                )

    def consume_start_cause(self) -> str | None:
        """Who started the charge that is now running, once: the last accepted Start's cause if it was
        sent within `START_CAUSE_TTL_S`, else `None` (the charger started by itself or something else
        started it), or `charger_own` for a zappi's boost timer in Eco+. Read by the session recorder
        (`sessions/recorder.py`).
        """
        hint = self._start_cause
        self._start_cause = None
        cause: str | None = None
        if hint is not None and (dt_util.utcnow() - hint[1]).total_seconds() <= START_CAUSE_TTL_S:
            cause = hint[0]
        elif self.on_own_solar and self.charge_origin == "solar":
            # On its own solar regulation the charger begins the charge when the surplus comes, which may be hours
            # after the sun's start selected that mode.
            cause = "solar"
        if cause == "solar" and self.boosts_on_own_solar:
            # Its own boost timer runs in that mode: the charge is the charger's, from the grid, also when the sun's
            # start selected the mode a moment ago (a car plugged in while the timer is on). Told as such, so the
            # record keeps it apart from the sun's charge (`sessions.recorder.HINT_CHARGER_OWN`).
            return "charger_own"
        return cause

    def _look_at_stop_exit(self) -> None:
        """What became of the start last sent to a charger that read its stop option (`decide.stop_exit`). Refused
        twice in a row, the charger has learnt to rest: its stop ends a session of its own that no command begins
        again, so from now on SpotNav's stops put it in its own solar mode (`_stop_locked`). Kept over a restart
        with the charger's own memory, and forgotten with its entry. A charger that has learnt it and then takes
        two starts out of its stop in a row (after load balancing's stop for an overload, or Stopped chosen at the
        charger), neither of them sent just after a plug-in (`stop_exit.counts_as_taken`), unlearns it: it is stopped
        as any charger again. Looked at when the charger reports and before the next start goes
        out."""
        sent_at = self._stop_exit_sent_at
        if sent_at is None:
            return
        mode = self.adapter.path.mode()
        if mode not in (None, MODE_STOP):
            self._stop_exit_left = True
        stop_sent_at = self._stop_sent_at
        now = dt_util.utcnow()
        verdict = stop_exit.judge(
            elapsed_s=(now - sent_at).total_seconds(),
            at_stop=None if mode is None else mode == MODE_STOP,
            left_stop=self._stop_exit_left,
            charging=bool(self.charging),
            stopped_since=stop_sent_at is not None and stop_sent_at >= sent_at,
            connected=self.adapter.vehicle_connected(),
        )
        if verdict is None:
            return
        self._stop_exit_sent_at = None
        if verdict == stop_exit.TAKEN:
            self._stop_exit_refusals = 0
            self._stop_exit_refused_at = None
            if self.adapter.rests and self._stop_exit_counts:
                self._stop_exit_taken += 1
                if self._stop_exit_taken >= stop_exit.STOP_EXIT_TAKEN_STARTS:
                    self._stop_exit_taken = 0
                    self.adapter.path.forget_rest()
                    _LOGGER.info(
                        "SpotNav charger %s: the charger left its stop for a command, twice in a row, so it rests in "
                        "its own solar mode no more; from now on SpotNav stops it as any charger",
                        self.entry_id,
                    )
                    self._save_memory_soon()
        elif verdict == stop_exit.REFUSED and self.adapter.rests:
            # Still one that takes no command out of its stop: a start it took before was something else.
            self._stop_exit_taken = 0
        elif verdict == stop_exit.REFUSED:
            last = self._stop_exit_refused_at
            self._stop_exit_refusals = stop_exit.refusals_in_a_row(
                self._stop_exit_refusals, None if last is None else (now - last).total_seconds()
            )
            self._stop_exit_refused_at = now
            if self._stop_exit_refusals >= stop_exit.STOP_EXIT_REFUSALS:
                self._stop_exit_refusals = 0
                self._stop_exit_refused_at = None
                self.adapter.path.learn_rest()
                # A warning: it changes what every stop of this charger does from now on, and a person reading the
                # log should find when and why.
                _LOGGER.warning(
                    "SpotNav charger %s: the charger did not leave its stop for a command, twice in a row (one "
                    "whose sessions are authorised at the charger does not); from now on it rests in its own solar "
                    "mode where SpotNav would stop it",
                    self.entry_id,
                )
                self._save_memory_soon()

    def set_start_cap(
        self,
        cap: Callable[[], float | None] | None,
        *,
        reserve: Callable[[float | None], None] | None = None,
        record: Callable[[float, str], None] | None = None,
    ) -> None:
        """Set (or clear) what a start may give the car: the site's allowance in amps while active
        control is on and the measurements are usable, else `None` (no cap). `reserve` is told what a
        capped start took (`None` when it did not go out), so the site gives a second start in the same
        tick only what is left. `record` is told every current that goes to the charger by any path but
        the site's own regulator (a start, a resend after a blip, the deferred session write, the sun's
        own write), with its reason: the site's damper and step guard then know what is on the charger,
        and an overload never reads as "no change" against an older, lower value."""
        self._start_cap = cap
        self._start_reserve = reserve if cap is not None else None
        self._site_record = record if cap is not None else None

    def set_test_hold(self, holds: Callable[[], bool] | None, *, refused: Callable[[], None] | None = None) -> None:
        """Set (or clear) the site's hold of its chargers during a person's hardware test (`site/charger_test_hold.py`):
        while `holds` answers true, no start of this charger goes out (`_held_for_test`), and `refused` is told."""
        self._test_hold = holds
        self._test_hold_refused = refused if holds is not None else None

    def _held_for_test(self) -> bool:
        """Whether the site's hardware test holds this charger stopped now. A probe that fails holds nothing: the
        charger then stays counted at its current in the home battery's cap, which is the side that is safe."""
        holds = self._test_hold
        if holds is None:
            return False
        try:
            held = bool(holds())
        except Exception:  # noqa: BLE001 - see the docstring
            _LOGGER.debug("SpotNav charger %s: the hardware test's hold could not be read", self.entry_id, exc_info=True)
            return False
        if held and self._test_hold_refused is not None:
            try:
                self._test_hold_refused()
            except Exception:  # noqa: BLE001 - only what is armed again at the release
                _LOGGER.debug("Telling the site about a refused start failed", exc_info=True)
        return held

    def _site_capped_amps(self, amps: float) -> float:
        """`amps`, but never more than the site allows this charger now (`set_start_cap`), and never
        below the charger's minimum on that account: a write that is not a start cannot be refused (the
        charger may already run on a cleared limit), and the site's regulator lowers or pauses from there,
        knowing what was written (`_tell_site`)."""
        allowance = self._start_allowance_a()
        if allowance is None:
            return amps
        # Not a start: a running charge's floor (`running_min_current_a`) is the least it is written at.
        floor = self.running_min_current_a
        return min(amps, max(amps_at_floor(floor, floor), amps_at_floor(allowance, floor)))

    @property
    def start_needs_a(self) -> float:
        """The least allowance a capped start of this charger goes out at (`_start_needs_a` of its start floor)."""
        return self._start_needs_a(self.min_current_a)

    @staticmethod
    def _start_needs_a(floor: float) -> float:
        """The least allowance a capped start goes out at: the floor, and for a floor below 6 A (a DC charger's, given a
        power whose grid draw at the lowest limit is not yet measured) `EVDC_START_MARGIN_A` more, so a start at the
        floor never takes the whole allowance."""
        if floor < DEFAULT_MIN_CURRENT_A:
            return floor + EVDC_START_MARGIN_A
        return floor

    def _tell_site(self, amps: float, reason: str) -> None:
        """Tell the site a current that went to the charger outside its regulator. Never raises."""
        record = self._site_record
        if record is None:
            return
        try:
            record(float(amps), reason)
        except Exception:  # noqa: BLE001 - a failing note must not fail the write; the regulator's check still holds
            _LOGGER.debug("Telling the site about a written current failed", exc_info=True)

    def _written_amps(self, amps: int, outcome: str) -> float:
        """What the charger carries after an in-effect write of `amps`: the adapter may have written more
        (Easee's start floor), and an unchanged write leaves what the charger reports. The higher of the
        two, the safe side for a fuse."""
        current = self.adapter.current
        known: float | None
        if outcome == ASSIGN_UNCHANGED:
            known = current.setpoint_a()
        else:
            known = getattr(current, "last_written_a", None)
        return float(amps if known is None else max(amps, known))

    def _reserve_start(self, amps: float | None) -> None:
        reserve = self._start_reserve
        if reserve is None:
            return
        try:
            reserve(amps)
        except Exception:  # noqa: BLE001 - a failing reservation must not block a start; the regulator still follows
            _LOGGER.debug("Start reservation failed", exc_info=True)

    def _start_allowance_a(self) -> float | None:
        cap = self._start_cap
        if cap is None:
            return None
        try:
            return cap()
        except Exception:  # noqa: BLE001 - a failing cap must not block a start; the regulator still follows
            _LOGGER.debug("Start cap failed", exc_info=True)
            return None

    async def async_take_min_soc_charge(self, origin: str) -> None:
        """The car reached its minimum charge level and the strategy takes the floor's charge over with no command
        (the execution boundary decided it, in its feed): a plan window open now (`plan_window`) or the sun
        (`solar`), which decides it on its next reading."""
        async with self._lock:
            # The core handed the floor's charge over in the boundary's feed, before this (`MinSocEnd`).
            if self._owner_origin != origin:
                return
            _LOGGER.info("SpotNav charger %s: the car is at its minimum charge level; %s takes the charge over", self.entry_id, origin)
            await self._async_save_quietly()
            self._notify()

    async def async_battery_probe_start(self, amps: int, *, capped: bool = False) -> bool:
        """Resume a charge that load balancing paused, at `amps`, as a battery probe.

        Only while `paused_by_balancing`. The charge restarts at `amps` (the car's minimum), but the
        request on record is kept: the plan's current stays what the car is climbing to. Takes the
        operation lock, after the execution boundary's gate (`_automatic`). `False` when nothing was started.
        """
        async with self._automatic(AUTOMATIC_BALANCING_RESUME):
            token = self._runner.begin()
            charging = self._core_facts(
                lambda: {"charging": self.charging}, core_events.BalancingResume.kind, token=token
            )
            note: dict[str, Any] = {"outcome": None, "token": token}
            try:
                return await self._battery_probe_start_locked(amps, capped, note)
            finally:
                self._core_end_event(
                    token, charging, lambda: core_events.BalancingResume(**charging), outcome=note["outcome"]
                )

    async def _battery_probe_start_locked(self, amps: int, capped: bool, note: dict[str, Any]) -> bool:
        """`async_battery_probe_start` itself, with the boundary's lock and the operation lock held."""
        origin, _plan_charge = self._balancing.charge or (None, False)
        # The core decides who may resume and when (the gate, a safety stop's gap). No verdict: nothing is started.
        verdict = self._runner.verdict(core_events.BalancingResume(charging=self.charging), note["token"])
        if verdict is None or self._shut_down or ("start", "balancing_resume") not in verdict:
            return False
        kept = self._requested_current_a
        # The charge balancing paused goes on as what it was: the plan's, a person's or the sun's. One that does not go
        # out (no room still, the command failed) is still the one balancing holds back, unless the car was unplugged
        # meanwhile: the resume's result decides it.
        note["outcome"] = CommandOutcome(False)
        # Nobody's charge held back on a charger that has learnt to rest: it was stopped at rest, for an overload
        # (`_regulated_stop`). It is given back its rest, the charger's own solar mode, never a charge nobody asked for.
        rest = origin is None and self.adapter.rests
        executed = await self._start_locked(
            amps, capped=capped, cause=None if origin in (None, "manual") else origin, rest=rest
        )
        note["outcome"] = CommandOutcome(executed, rested=executed and rest)
        if not executed:
            return False
        if rest:
            # No charge was started: what the charger charges at rest is its own.
            self._start_cause = None
        # A charge the charger began by itself stays its own (no origin), not a start with no cause. The resume's result
        # gives the session its owner (the charge it paused), saved with that decision; the session record still
        # learns who started it.
        if self._start_cause is not None and origin is not None:
            self._start_cause = (origin, self._start_cause[1])
        if kept is not None and self._requested_current_a != kept:
            self._requested_current_a = kept
            await self._async_save()
            self._notify()
        return True

    async def _start_locked(
        self,
        amps: int | None = None,
        *,
        manual: bool = False,
        cause: str | None = None,
        capped: bool = True,
        rest: bool = False,
    ) -> bool:
        """The start itself, with the operation lock held (`_start_command_locked`). A start of ours is on its way
        (`_start_in_flight`) from the moment the charge is SpotNav's until this returns."""
        if manual:
            # A person's Start: a raise of the car's limit is expected again in this plug-in.
            self.clear_limit_raise_given_up()
        try:
            return await self._start_command_locked(amps, manual=manual, cause=cause, capped=capped, rest=rest)
        finally:
            self._start_in_flight = False

    async def _retry_power_start_write(self, amps: int, outcome: str) -> str:
        """A DC charger's session-start limit write that was held by the write interval or failed, tried once more
        once the interval allows (at most the policy's interval). Under `_assign_lock`."""
        if outcome not in (ASSIGN_RATE_LIMITED, ASSIGN_WRITE_FAILED):
            return outcome
        # A failed write took its place in the write interval too: the retry waits for it.
        wait_s = self.adapter.current.wait_s()
        if wait_s > max(self.adapter.policy.min_interval_s, 1.0):
            return outcome
        if wait_s > 0:
            await power_start_retry_sleep(wait_s)
        return await self._assign_current_locked(amps, verify=False, reason=WRITE_SESSION_START)

    def _power_start_limit_ok(self, outcome: str | None, amps: int | None) -> bool:
        """Whether a DC charger may be started: the session-start limit is in effect, or the limit it carries reads
        at or below what it may draw now (`amps`, the current the start asked for within the site's allowance; with
        none, the allowance, else its ceiling). Started otherwise, it would charge at whatever its register holds, up
        to its whole rating."""
        if outcome in IN_EFFECT_OUTCOMES:
            return True
        bound: float | None = amps
        if bound is None:
            bound = self._start_allowance_a()
        if bound is None:
            ceiling = getattr(self.adapter.current, "max_a", None)
            bound = ceiling() if callable(ceiling) else None
        carried = self.adapter.current.read_back_a()
        return bound is not None and carried is not None and carried <= bound

    async def _capped_start_unlimited(self, outcome: str, allowance: float | None) -> bool:
        """Whether a start capped by the site must not go out: its current write was refused by the charger's write
        interval, failed, or found the charge point or the number unreadable (`START_WRITE_NOT_TAKEN`), and what the
        charger carries, read from it now (`_async_known_carried_a`), is unknown or above what the site allows.
        Started then, it would charge at whatever it carries, with the site's margin reserved for less.

        Never for a start with no cap (no load balancing, or the site's allowance unreadable), a charge already on
        (its current is the regulator's to lower), or a write that is on its way by design: a number that exists
        only once the session runs is written when it appears (`_start_write_pending`). With `_assign_lock` held."""
        if allowance is None or self._control_on or outcome not in START_WRITE_NOT_TAKEN:
            return False
        if outcome == ASSIGN_TARGET_UNAVAILABLE and self.adapter.policy.session_bound:
            return False
        carried = await self._async_known_carried_a()
        return carried is None or carried > allowance + 1e-9

    async def _hold_start_unlimited(self, allowance: float, outcome: str) -> None:
        """A capped start that did not go out because its current could not be written (`_capped_start_unlimited`):
        held back as a start with no room is (`balancing_held`), so the regulator's resume asks again, and the write
        is tried again with it, no more often than it resumes any charge (`start_held_unwritten`)."""
        # Said, saved and told once per hold: the resume asks again, and finds the same.
        repeated = self._start_unwritten_told
        _LOGGER.log(
            logging.DEBUG if repeated else logging.INFO,
            "SpotNav charger %s: not started, its current could not be set to the %.1fA the site allows (%s) and the "
            "charger carries more or cannot be read; load balancing starts it once it can",
            self.entry_id,
            allowance,
            outcome,
        )
        self._start_held_back = True
        self._start_unwritten = True
        self._start_unwritten_told = True
        if not repeated:
            await self._async_save()
            self._notify()

    async def _hold_start_for_room(self, allowance: float, floor: float) -> None:
        """A start load balancing held back for want of room (`allowance` below `floor`): the charge that was asked
        for waits for headroom as what it is (the plan's, a person's, the sun's), as the start's result says
        (`balancing_held`, which the core keeps); the regulator's resume gives it back that origin."""
        # Said once per hold-back: a start asked again at each look while there is no room logs at debug.
        _LOGGER.log(
            logging.DEBUG if self._start_held_back else logging.INFO,
            "SpotNav charger %s: not started, the site allows %.1fA (below the %sA floor)",
            self.entry_id,
            allowance,
            floor,
        )
        self._start_held_back = True
        await self._async_save()
        self._notify()

    async def _start_command_locked(
        self,
        amps: int | None = None,
        *,
        manual: bool = False,
        cause: str | None = None,
        capped: bool = True,
        rest: bool = False,
    ) -> bool:
        """The start itself, with the operation lock held: record the requested current (if known) and
        start charging.

        * `manual` marks a person deciding to charge. It clears any recorded target stop and is not vetoed
          by a reading at or above the target: with no plan there is nothing to enforce. The veto lives in
          `_async_start_window`, which only the scheduled path uses.
        * `requested_current_a` is set only from an explicit request: the `amps` argument, else the current the
          person set (`_setting_amps`: a plan made at an older one is stale), else the active plan's amps. Otherwise it is preserved across a stop and never backfilled from the entity's live
          setpoint; with nothing known it stays `None`, never 0.
        * The request is recorded, not applied, unless this charger opted in to `ChangeConfiguration`
          (`CONF_CURRENT_CONTROL`). By default the current-limit entity is never written, since that would
          send a persistent charging profile. The recorded request is what the dashboard reports and what
          the load balancer computes against.
        * A start capped by the site goes out only with its current in effect, or with the charger carrying no more
          than the site allows (`_capped_start_unlimited`); else it is held back for the regulator's resume, as a start
          with no room is. A charger that takes a current only once it runs (`ignored_while_paused`, a session-bound
          number) is started and written at once, as before.
        * A start that is not the sun's sets a charger forced to one phase back to three first
          (`_restore_three_phases_locked`): only the sun's charges switch phases. So does a start of the sun's once
          phase switching was turned off: the next start of any kind leaves the one phase we set behind. A charge that
          runs when the setting is turned off is left as it is (no extra interruption).
        * `rest`: load balancing's resume of a charger it stopped at rest in its own solar mode
          (`_battery_probe_start_locked`). It selects that mode again, as the rest that was stopped, and starts no
          charge.
        * After load balancing's stop for an overload (`_overload_stopped`) the charger's own solar mode is selected
          only with room for the whole switched current, whoever asks (the sun's start as well as the regulator's
          resume): what the charger drew there was too much for the fuse, and it may draw it again.
        """
        self._start_held_back = False
        self._start_unwritten = False
        if self._held_for_test():
            # A person's hardware test holds every charger of the site stopped (`site/charger_test_hold.py`): nothing
            # goes out, as a start whose control is unavailable. Its plan is armed again when the hold ends.
            _LOGGER.debug("SpotNav charger %s: not started, a hardware test of the site runs", self.entry_id)
            self._notify()
            return False
        if self.hands_off:
            # The car discharges through the charger: nothing goes out until the discharge ends (`_stop_locked`).
            _LOGGER.debug("SpotNav charger %s: not started, the car discharges", self.entry_id)
            self._notify()
            return False
        if manual or cause != "solar" or not self.phase_switching_option:
            await self._restore_three_phases_locked()
        # Whatever balancing paused before is over (this start is a charge of its own), and a person's start overrules
        # what the car ended before: the core decided both where the start began.
        if manual and self._target_stop is not None:
            self._target_stop = None
            await self._async_save()
        explicit_amps = amps if amps is not None else self._setting_amps()
        if explicit_amps is None and self.plan is not None:
            explicit_amps = self.plan.amps
        if explicit_amps is None and manual:
            # A person's Start with no current named and no plan (a paused Auto keeps none): the last current
            # asked for, so the start is still capped by load balancing as every start is.
            explicit_amps = self._requested_current_a
        reserved = False
        # A DC charger (`CURRENT_CONTROL_POWER`) is started only with its power limit in effect (`_power_start_limit_ok`).
        start_limit_ok = True
        # The sun's start on a charger with a solar regulation of its own selects that mode (`own_solar_regulation`),
        # and so does the resume of a charger that was stopped at rest there (`rest`).
        own_solar = rest or (cause == "solar" and not manual and self.own_solar_regulation)
        if self.is_switch_only:
            # A charger whose current cannot be set draws its whole switched current from the moment it starts: with
            # active control on it starts only where the site has room for all of it, and the request is recorded
            # (never written). Held back, the charge waits for the regulator's resume as any held-back start does.
            if explicit_amps is not None:
                self._validate_amps(explicit_amps)
                self._requested_current_a = explicit_amps
            # On its own solar regulation the charger takes the surplus alone, from its minimum up. Not once load
            # balancing stopped it for an overload: it may draw its whole current in that mode too (its own boost, a
            # share from the grid), so the mode comes back only with room for all of it.
            needed = (
                self.min_current_a if own_solar and not self._overload_stopped else self.switched_current().amps
            )
            switch_too_low: float | None = None
            try:
                async with self._assign_lock:
                    allowance = self._start_allowance_a() if capped else None
                    if allowance is not None and allowance < needed:
                        switch_too_low = allowance
                    elif allowance is not None:
                        self._reserve_start(math.ceil(needed - 1e-9))
                        reserved = True
                if switch_too_low is None and explicit_amps is not None:
                    await self._async_save()
            except BaseException:
                if reserved:
                    self._reserve_start(None)
                raise
            if switch_too_low is not None:
                await self._hold_start_for_room(switch_too_low, needed)
                return False
        elif explicit_amps is not None:
            self._validate_amps(explicit_amps)
            self._requested_current_a = explicit_amps
            too_low: float | None = None
            # A capped start whose current write did not take, the charger carrying more: not started.
            unlimited: tuple[float, str] | None = None
            try:
                # Under `_assign_lock` from the allowance to the write: a regulator write lowering this charger
                # that is on its way lands first, and the start never sends a current decided before it.
                async with self._assign_lock:
                    # With active control on, a start never gives the car more than the site allows now:
                    # `min(request, allowance)`, and no start at all below the floor (the request stays on
                    # record, so the regulator resumes the charge when headroom returns).
                    allowance = self._start_allowance_a() if capped else None
                    floor = self.min_current_a
                    if allowance is not None and allowance < self._start_needs_a(floor) - 1e-9:
                        too_low = allowance
                    else:
                        if allowance is not None:
                            explicit_amps = min(explicit_amps, amps_at_floor(allowance, floor))
                            # Taken now, before the next await: a start beside this one in the same tick on the
                            # same site reads the allowance less this.
                            self._reserve_start(explicit_amps)
                            reserved = True
                        if self.current_control == CURRENT_CONTROL_CHANGE_CONFIGURATION:
                            outcome = await self._assign_current_locked(
                                explicit_amps, verify=False, reason=WRITE_SESSION_START
                            )
                            if await self._capped_start_unlimited(outcome, allowance):
                                unlimited = (cast(float, allowance), outcome)
                        elif self._writes_current_at_start and not self.adapter.policy.ignored_while_paused:
                            outcome = await self._assign_current_locked(
                                explicit_amps, verify=False, reason=WRITE_SESSION_START
                            )
                            if self.current_control == CURRENT_CONTROL_POWER and not self._control_on:
                                # Start is about to be pressed: only with this limit in effect.
                                outcome = await self._retry_power_start_write(explicit_amps, outcome)
                                start_limit_ok = self._power_start_limit_ok(outcome, explicit_amps)
                            # A session-bound number is not there before the session: write when it appears.
                            self._start_write_pending = (
                                outcome == ASSIGN_TARGET_UNAVAILABLE and self.adapter.policy.session_bound
                            )
                            if self.current_control != CURRENT_CONTROL_POWER and await self._capped_start_unlimited(
                                outcome, allowance
                            ):
                                unlimited = (cast(float, allowance), outcome)
                if too_low is None and start_limit_ok and unlimited is None:
                    await self._async_save()
            except BaseException:
                # Nothing went out: the site's margin is not on its way to this charger.
                if reserved:
                    self._reserve_start(None)
                raise
            if too_low is not None:
                await self._hold_start_for_room(too_low, self._start_needs_a(self.min_current_a))
                return False
            if unlimited is not None:
                if reserved:
                    self._reserve_start(None)
                await self._hold_start_unlimited(*unlimited)
                return False
        elif self.current_control == CURRENT_CONTROL_POWER and self._writes_current_at_start and not self._control_on:
            # No current named: the limit the charger carries must still be within what it may draw.
            start_limit_ok = self._power_start_limit_ok(None, None)
        if not start_limit_ok:
            if reserved:
                self._reserve_start(None)
            _LOGGER.warning(
                "SpotNav charger %s: the DC charger is not started; its power limit could not be set to what the site "
                "allows, and it would start at %s A",
                self.entry_id,
                self.adapter.current.read_back_a(),
            )
            self._notify()
            return False
        executed = True
        # From here the charge is SpotNav's, whoever asked (a window, a manual Start, a webhook,
        # solar or hybrid execution): the hold of a charge that starts by itself leaves it alone.
        was_owner = self._core_owner
        self._start_in_flight = True
        was_unfed = self._command_unfed
        # The start's owner (a plan window's start is the plan's; a person's, the sun's or a webhook's is not, and
        # stays outside the stop of a charge that strays from a replaced plan), until its result is fed at the feed's
        # end.
        self._command_unfed = SENT_START
        # A start in effect in the other mode (a plan window finds the charger on its own solar regulation, or the sun
        # finds it on the start option at a window's end) is still to be sent: it changes what the charger does.
        if not self._control_on or self.adapter.in_other_start_mode(own_solar=own_solar):
            # Recorded before the first await: an accepted Start the charger has not answered is not
            # a failure, and the observation must not blame the car (see `charge_progress.py`).
            # What became of the start before this one, where it is watched, and whether this one leaves the stop.
            self._look_at_stop_exit()
            leaves_stop = self.adapter.path.mode() == MODE_STOP
            sent_at = self._start_sent_at = dt_util.utcnow()
            self._last_switch_command = ("on", sent_at)
            self._last_switch_own_solar = own_solar
            # Recorded before the command: a charger that reports charging before the command returns
            # opens its session record at once, and the record must know who started it.
            was_cause = self._start_cause
            self._start_cause = (("manual" if manual else cause or "other"), sent_at)
            try:
                if rest:
                    executed = await self.adapter.async_rest()
                elif own_solar:
                    executed = await self.adapter.async_own_solar()
                else:
                    executed = await self.adapter.async_start(explicit_amps)
                if executed:
                    # A start went out after any stop before it: a stop from now on is a new decision.
                    self._stop_settle_since = None
                    self._set_own_stop(False)
                    if self._overload_stopped:
                        # Kept across a restart: cleared there too, or a restart would hold the car to the whole
                        # current once more for a stop a start has already answered.
                        self._overload_stopped = False
                        self._save_memory_soon()
                    if leaves_stop and self.adapter.path.learns_rest:
                        # A charger that may learn to rest, or unlearn it: watched for whether it leaves its stop for
                        # a command. The mode asked for may show already (the select's own echo, set while the command
                        # ran).
                        self._stop_exit_sent_at = sent_at
                        self._stop_exit_left = self.adapter.path.mode() not in (None, MODE_STOP)
                        plugged_in_at = self.plugged_in_at
                        self._stop_exit_counts = stop_exit.counts_as_taken(
                            None if plugged_in_at is None else (sent_at - plugged_in_at).total_seconds()
                        )
            except BaseException:
                # The command failed outright: whatever it was to begin is not ours, nor anybody's.
                if reserved:
                    self._reserve_start(None)
                self._start_cause = was_cause
                self._start_sent_at = None
                self._start_write_pending = False
                self._command_unfed = was_unfed
                raise
            if not rest and not own_solar:
                # Watched for whether the car takes it: a start the charger could not be sent counts only where its
                # status says the charge is finished (a Zaptec takes its switch away then).
                self._start_not_taken.note_start(
                    sent_at,
                    executed=bool(executed),
                    finished_at_rest=self.adapter.control_at_rest()
                    and self.adapter.connection()[0] == CONNECTION_FINISHED,
                )
            if not executed:
                # The command never went out: nothing is awaiting an answer, and nothing may say so.
                if reserved:
                    self._reserve_start(None)
                self._start_cause = was_cause
                self._start_sent_at = None
                self._start_write_pending = False
                self._command_unfed = was_unfed
            elif (
                explicit_amps is not None
                and self._writes_current_at_start
                and self.adapter.policy.ignored_while_paused
            ):
                # A charger that only stores a value while paused takes it once it is running; the site may
                # have less room than when the start was decided.
                await self._async_assign_current_outcome(
                    explicit_amps, reason=WRITE_SESSION_START, capped=capped
                )
        if executed:
            self._start_unwritten_told = False
            started_at_a = getattr(getattr(self.adapter, "path", None), "started_at_a", None)
            if started_at_a is not None:
                # A start that is itself a current write (ABB's): the site learns what it wrote.
                self._tell_site(started_at_a, WRITE_SESSION_START)
            # Whoever started it (a plan, the sun, hybrid, a person, a resume), a charge is on: a target's stop
            # no longer describes the charger.
            self._end_target_stop(LAPSE_CHARGE_STARTED)
        if executed and self._core_owner != was_owner:
            await self._async_save_quietly()
        self._notify()
        return executed
