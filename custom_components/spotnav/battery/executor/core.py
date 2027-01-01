"""The executor itself: one battery's write path as a state machine stepped once a look. The order of a look is here
(`step`); its rules live in the mixins beside it, each on the one state."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

from ...core.clock import fixed_offset, stamp_after_step_back
from ..commands import WATCHDOG_S, BrandControl, Native, battery_volts
from ..learned import SOURCE_LEARNED
from ..ledger import Ledger
from ..monitor import Monitor
from ..plan_model import ACTION_EXPORT_DISCHARGE, ACTION_GRID_CHARGE, ACTION_HOLD
from .claims import Claims
from .const import (
    BLOCKED_RESTORE_S,
    CALL_TIMEOUT_BLOCK_S,
    CHARGE_WRITE_RESERVE,
    DAILY_WRITE_CAP,
    MANAGEMENT_BLOCK_S,
    RATE_STEP_KW,
    RATE_TOLERANCE_KW,
    RATE_UP_DWELL_S,
    _BUDGET_REASONS,
    _FUSE_HANDED_BACK,
    _NO_VALUE,
    _PROBE_UNBLOCKED,
    _SELF_CLEARING,
)
from .expiry_probe import ExpiryProbe
from .fuse import hold_headroom_ok
from .handback import HandBack
from .helpers import _event
from .judge import Judge
from .ordering import Ordering
from .peak_cover import PeakCover
from .rate import Rate
from .renewal import Renewal
from .rules import Rules
from .state import ExecInputs, ExecState, Op, StepResult
from .values import _restore_value
from .writer import Writer


class Executor(ExpiryProbe, HandBack, Ordering, Claims, Renewal, PeakCover, Judge, Writer, Rate, Rules):
    """One battery's write path: the brand's control, the ledger and the monitor, and the state."""

    def __init__(
        self, control: BrandControl, ledger: Ledger | None = None, monitor: Monitor | None = None,
        state: ExecState | None = None, *, watchdog_s: int | None = None,
    ) -> None:
        self.ledger = ledger or Ledger()
        self.monitor = monitor or Monitor()
        self.state = state or ExecState()
        # A stored state runs (and hands back) with the recipe variant and the hold variant it was written with, and
        # with the targets per phase when it ran them (their roles are the phased control's).
        control = control.with_recipe(self.state.recipe) if self.state.recipe is not None else control
        control = control.with_hold(self.state.variant) if self.state.variant else control
        self.control = control.with_phases(True) if self.state.phased else control
        self.state = replace(
            self.state, variant=self.control.variant, phased=self.control.phased, recipe=self.control.recipe or None,
        )
        #: The caller's own window, if it gave one (`watchdog_s`); a change of recipe keeps it.
        self._watchdog_given = watchdog_s
        #: The window written into a command that carries one (a timeout, an autorepeat, a lease's duration): the
        #: recipe's expiry window (`Expiry.window_s`), `WATCHDOG_S` where it states none; a caller's own wins.
        self.watchdog_s = watchdog_s if watchdog_s is not None else int(self.control.expiry.window_s or WATCHDOG_S)
        #: What a state that depends on the plant is filled in with (`BrandControl.wanted`): the SoC, the rating and the
        #: optional roles this plant lacks, as of the last look; not stored.
        self._soc_pct: float | None = None
        self._rated_kw: float | None = None
        self._capacity_kwh: float | None = None
        #: The battery's highest voltage read now and the inputs that read one (`BrandControl.battery_volts`), for a
        #: current worked out from a power (`commands.amps_of`); not stored.
        self._volts: float | None = None
        self._inputs = 1
        #: Roles idle until their switch takes the plant, waited for since (`Writer._waits_awake`); not stored.
        self._wake_since: dict[str, datetime] = {}
        #: The plan's grid charge runs as a hold now (`_charge_or_hold`); not stored.
        self._charge_held = False
        #: The renewed roles read as expired in the running expiry test (`ExecInputs.expiry_probe`), and those that
        #: changed there to anything but the device's documented fallback (`diverged`: another writer); not stored:
        #: a restart ends the test.
        self.expired: tuple[str, ...] = ()
        self.diverged: tuple[str, ...] = ()
        #: The value the command role was owned at when SpotNav's next write to it went out (a renewal, a change of
        #: power or of action; `BrandControl.command_role`): kept across that write's read-back, so a reading that is
        #: none of SpotNav's is someone else's at once, also while the write is awaited. Not stored.
        self.renewal_owned: dict[str, str] = {}
        #: The values SpotNav itself set for the command role lately, with when it last set each (`OWN_RECENT_S`,
        #: `_known_command`). Not stored.
        self.own_recent: dict[str, datetime] = {}
        #: Since when a hand-back has waited for a first reading of the command role (`BrandControl.command_role`):
        #: nothing is written blind (after a restart the integration may not have polled yet); `_command_unread`.
        self.command_wait_since: datetime | None = None
        #: That wait was told (once in the log, `claims.COMMAND_WAIT_TELL_S`); not stored.
        self.command_wait_told = False
        #: A hand-back that ended with the command role given up was told in the log (`HandBack._tell_command_left`),
        #: until one ends that left nothing; not stored.
        self.command_left_told = False
        #: The running hand-back read the command role as SpotNav's own only by its kind and said so in the change
        #: log (`Claims._own_in_hand_back`): once a hand-back; not stored.
        self.own_command_told = False
        #: Since when the running hand-back has waited for a first reading of each role it would write back
        #: (`BrandControl.restore_own_only`, `_restore_unread`), every unread role from the look it was first seen
        #: unread: they wait together, not one after the other; not stored.
        self.restore_wait_since: dict[str, datetime] = {}
        #: In the running expiry test, the control's silence was put in the target (`Expiry.silence`: a dead-man the
        #: integration renews, stopped by a write); not stored: a restart ends the test.
        self.silenced = False
        #: In this look a near fuse ends a hurried hand-back's wait for a first reading after a restart
        #: (`HandBack._hurry`, `_command_unread`, `_restore_unread`); never kept from one look to the next.
        self._fuse_blind = False
        #: After a restart, the roles read by the device's answer that the hand-back writes back whatever they read
        #: (`HandBack._answers_lost`), until it ends; not stored: the next restart finds them again.
        self.answers_lost: tuple[str, ...] = ()
        self._absent: frozenset[str] = frozenset()
        #: When a hold's surplus follow last raised its limit (`_follow_surplus`); not stored, and cleared on entering,
        #: on a change of action and on a hand-back, like the per-phase raise (`ExecState.phase_raised_at`).
        self._surplus_raised_at: datetime | None = None

    def _sense(self, inputs: ExecInputs) -> None:
        facts = inputs.facts
        self._soc_pct, self._rated_kw, self._capacity_kwh = facts.soc_pct, facts.max_charge_kw, facts.capacity_kwh
        if self.control.rating_read:
            # Shares of the rating as the plant reads it (Fronius's WChaMax), never of a learnt one or a lower plant
            # maximum: a learnt rating below the real base would ask for more than the rate (`BrandControl.rating_read`).
            learnt = facts.sources.get("rated_charge") == SOURCE_LEARNED
            self._rated_kw = None if learnt else facts.rated_charge_kw
        optional = self.control.optional_names()
        self._absent = frozenset(
            name for name in optional if (read := inputs.reads.get(name)) is None or not read.found
        )
        self._volts, self._inputs = battery_volts(self.control, inputs.reads)

    def found_states(self) -> dict[str, str]:
        """The state found before SpotNav first wrote each role it keeps a snapshot of, by entity id: what the
        battery's facts read in place of SpotNav's own value (`facts.battery_facts`), so a floor set for a hold is
        never taken for the battery's own and the plan does not see an empty battery."""
        state = self.state
        found = {
            row.entity_id: row.found for row in state.late.values() if row.found.strip().lower() not in _NO_VALUE
        } | {
            entity_id: row[0] for row in state.settle.values()
            if (entity_id := row[3]) and row[0].strip().lower() not in _NO_VALUE
        }
        return found | {
            state.entities[name]: value for name, value in state.snapshot.items()
            if name in state.entities and value.strip().lower() not in _NO_VALUE
        }

    @property
    def _daily_cap(self) -> int:
        """The day's setting writes (`BrandControl.write_cap`; 96 unless the recipe says less)."""
        return min(DAILY_WRITE_CAP, self.control.write_cap("setting"))

    @property
    def _charge_reserve(self) -> int:
        return min(CHARGE_WRITE_RESERVE, self._daily_cap // 4)

    def use_phases(self, on: bool) -> bool:
        """Run the brand's targets per phase from now on, or not (`BrandControl.with_phases`); only while nothing is
        held, since the two controls have different roles. Whether the control now is as asked."""
        control = self.control.with_phases(on)
        if control is self.control:
            return self.control.phased == on
        if self.state.phase in ("active", "restoring") or self.state.holds_snapshot:
            return False
        self.control = control
        self.state = replace(self.state, phased=control.phased)
        return True

    def _per_phase(self, inputs: ExecInputs) -> bool:
        """Whether a grid charge asked for now runs as targets per phase."""
        return (
            self.control.phased and inputs.action == ACTION_GRID_CHARGE
            and (inputs.phase_caps_kw is not None or inputs.phase_probe_kw is not None)
        )

    def use_variant(self, name: str | None) -> bool:
        """Run the hold variant `name` from now on; only while nothing is held (never two variants' writes at once).
        Whether the control now runs it."""
        control = self.control.with_hold(name)
        if control is self.control:
            return self.control.variant == name
        if self.state.phase in ("active", "restoring") or self.state.holds_snapshot:
            return False
        self.control = control
        self.state = replace(self.state, variant=control.variant)
        return True

    def use_recipe(self, name: str | None) -> bool:
        """Run the recipe variant `name` from now on (`BrandControl.with_recipe`: empty for the brand's own); only
        while nothing is held, as `use_variant` (never two recipes' writes in one command). Whether the control now
        runs it."""
        control = self.control.with_recipe(name)
        if control is self.control:
            return self.control.recipe == (name or "")
        if self.state.phase in ("active", "restoring") or self.state.holds_snapshot:
            return False
        self.control = control
        self.state = replace(self.state, recipe=control.recipe or None, variant=control.variant)
        if self._watchdog_given is None:
            self.watchdog_s = int(control.expiry.window_s or WATCHDOG_S)
        return True

    @property
    def _export(self) -> bool:
        """Whether this instance runs the export limit (`commands.EXPORT_CONTROLS`)."""
        return self.control.kind == "export"

    # --- one look ---

    def _bound_restore_values(self, inputs: ExecInputs) -> None:
        """Keep each number's value to hand back inside what its entity takes now (`RoleRead.minimum`, `maximum`): a
        value found outside them (Solis's RC Timeout read 0 on a number of 1-30, SN-8K96) can never be written back,
        so the hand-back would wait for it forever. The nearest value the number takes is handed back instead, also
        for a hand-back that already waits.

        The value as found is kept beside it (`ExecState.restore_found`) and bounded again at each look: a maximum
        that drops for a while (a dynamic limit) lowers the value handed back only while it lasts, never for good."""
        state = self.state
        bounded: dict[str, Native] = {}
        found = dict(state.restore_found)
        for name, value in state.restore_values.items():
            if isinstance(value, bool) or not isinstance(value, int | float):
                found.pop(name, None)
                continue
            row = found.get(name)
            # The value as found, where this value is the one it was bounded to; another value is a new snapshot's own.
            original = row[0] if row is not None and row[1] == value else value
            read = inputs.reads.get(name)
            if read is None or read.entity_id != state.entities.get(name):
                continue
            low, high = read.minimum, read.maximum
            if low is not None and high is not None and low > high:
                continue
            inside = float(original) if low is None else max(float(original), low)
            inside = inside if high is None else min(inside, high)
            if inside != value:
                bounded[name] = original if inside == original else inside
            if inside == original:
                found.pop(name, None)
            else:
                found[name] = (original, inside)
        found = {name: row for name, row in found.items() if name in state.restore_values}
        if bounded or found != state.restore_found:
            self.state = replace(state, restore_values={**state.restore_values, **bounded}, restore_found=found)

    def step(self, inputs: ExecInputs) -> StepResult:
        # Every wait is counted in real time: the shell's local time would count an hour too much or too little over
        # a change of the local hour (`fixed_offset`). The day and the times logged and stored stay the local ones.
        inputs = replace(inputs, now=fixed_offset(inputs.now))
        now = inputs.now
        released = stamp_after_step_back(self.state.released_at, now, self.rearm_s)
        if released != self.state.released_at:
            # The clock stepped back further than the re-arm: the hand-back counts as now, so neither the re-arm nor a
            # block that clears by itself waits for the clock to come back (`core/clock.py`). Kept with the state.
            self.state = replace(self.state, released_at=released)
        self._bound_restore_values(inputs)
        self._sense(inputs)
        probing = self._probing(inputs)
        if not probing:
            self.expired = self.diverged = ()
            if self.silenced or (self.state.retake and self._silence_in_target()):
                # Also after a restart in the silence (`ExecState.retake` is stored, `silenced` is not).
                self._unsilence()
        events: list[dict[str, Any]] = []
        if not probing:
            inputs, held = self._charge_or_hold(inputs)
            if held != self._charge_held:
                self._charge_held = held
                if held:
                    events.append(_event(now, "charge_held", ACTION_HOLD, headroom_a=inputs.headroom_a))
        today = now.date().isoformat()
        if self.state.day != today:
            self.state = replace(
                self.state, day=today, writes_today=0, setpoint_writes_today=0, renewals_today=0, lapses_today=0,
                # A role still not handed back that was down to one try an hour stays so over midnight (a new day
                # must not bring a new day's worth of writes to a plant that takes none); every other count ends.
                restore_misses={
                    name: row for name, row in self.state.restore_misses.items()
                    if name in self.state.entities and self._restore_spent(name)
                },
            )
            if self.state.phase == "blocked" and self.state.blocked == "daily_write_cap" and not self.state.holds_snapshot:
                self.state = replace(self.state, phase="idle", blocked=None)
        state = self.state
        if (
            state.phase == "blocked" and (state.blocked or "").startswith(_SELF_CLEARING)
            and not state.holds_snapshot and state.released_at is not None
            and (now - state.released_at).total_seconds() >= (
                CALL_TIMEOUT_BLOCK_S if (state.blocked or "").startswith("call_timeout") else MANAGEMENT_BLOCK_S
            )
        ):
            self.state = replace(state, phase="idle", blocked=None, reason=None, given_up=())
            events.append(_event(now, "unblocked", state.blocked or ""))
        if (
            state.phase == "blocked" and state.holds_snapshot and (state.blocked or "").startswith("restore_failed")
            and (
                state.released_at is None
                or (now - state.released_at).total_seconds() >= max(BLOCKED_RESTORE_S, self.control.restore_retry_s or 0.0)
            )
        ):
            # Not the roles tried once an hour only (`restore_paced`): they stay given up through this try, and with
            # none other left nothing is tried.
            paced = self.restore_paced(now)
            if len(paced) < len(state.unrestored):
                events += self._begin_restore(now, "restore_again")
                self.state = replace(self.state, unrestored=paced)
        events += self._settle(inputs)
        events += self._late(inputs)
        self._retaken(inputs)

        events += self._observe(inputs)
        if self.state.phase == "active":
            reason = self._exit_reason(inputs)
            if reason is not None:
                events += self._begin_restore(now, reason)
        self._fuse_blind = False
        hurried, hurry_events = self._hurry(inputs)
        events += hurry_events
        self._unload_at_once(inputs)
        if probing and self.state.phase == "restoring" and (self.state.blocked or "").startswith(_PROBE_UNBLOCKED):
            # Handed back in the expiry test's silence for what the plant did after nothing more was written: that is
            # the test's to judge, never a lasting block of the control (the hand-back itself goes on).
            self.state = replace(self.state, blocked=None)
        persist_first = False
        written = set(self.state.written)
        if self.state.phase == "idle" and inputs.stopping is None:
            started, start_events = self._try_start(inputs)
            events += start_events
            persist_first = started
        elif self.state.phase == "active" and not self._riding_out():
            events += self._cover(inputs)
            if self.state.phase == "active":
                events += self._retarget(inputs)
        self._settle_retries(inputs)
        ops: list[Op] = []
        while not self._riding_out():
            events += self._precheck(inputs)
            batch = self._progress(inputs)
            ops += batch
            # A fuse hand-back writes all its roles in one look; so does a round of a fast watchdog's renewals.
            if not batch or not (self._fuse_hand_back() or (self._fast_renewal() and self.state.renew)):
                break
        self._left(inputs, ops)
        if hurried and (ops or hurry_events):
            # What a near fuse sent again, counted once it is written (`FUSE_SENDS`); a restore given up that was
            # tried again counts though it wrote nothing (a raise that still waits), so it is not tried at every look.
            sends = self.state.fuse_sends + 1
            self.state = replace(self.state, fuse_sends=sends, fuse_sent_at=now)
            events.append(_event(now, "fuse_near", ",".join(dict.fromkeys(op.role for op in ops)), sends=sends))
        events += [_event(now, "write", op.role, entity_id=op.entity_id, value=op.value, restore=op.restore)
                   for op in ops]
        if set(self.state.unshown) & (set(self.state.written) - written):
            # Before a role's first write for the holding (a crash before it reads back must know it may land), never
            # before a later one: a charge lowered for the fuse does not wait for the disk.
            persist_first = True
        if not ops:
            self._unload_idle_done(inputs)
            events += self._finish(inputs)
        return StepResult(self.state, tuple(ops), tuple(events), persist_first)

    def _charge_or_hold(self, inputs: ExecInputs) -> tuple[ExecInputs, bool]:
        """The plan's grid charge as a hold where it cannot run at the least rate (`fuse_headroom`: the fuse's room,
        or a yield to a held car, leaves less) and the hold may start or run (`hold_headroom_ok`, its own rules
        after): handed back, the plant would cover the house, and a car behind the meter, from the battery in the
        hour the plan charges it. Only where the shell allows it (`ExecInputs.hold_fallback`). A hold taken so stays
        `RATE_UP_DWELL_S` before the charge starts again, so a room that wobbles round the least rate does not
        switch the plant at every look. Never on a slow control (a cloud), which changes its action at its own pace
        and under its own write caps: the plan's slot alone (`gate.restricted`) holds there. Whether it holds is the
        second value."""
        if not inputs.hold_fallback or self.control.slow:
            return inputs, False
        if inputs.action == ACTION_HOLD:
            # Held by the shell under the plan's cap: the charge back waits the same dwell.
            return inputs, True
        if inputs.action != ACTION_GRID_CHARGE:
            return inputs, False
        held = replace(inputs, action=ACTION_HOLD, rate_kw=0.0, phase_caps_kw=None)
        state = self.state
        if (
            self._charge_held and state.phase == "active" and state.action == ACTION_HOLD
            and state.rate_changed_at is not None
            and (inputs.now - state.rate_changed_at).total_seconds() < RATE_UP_DWELL_S
        ):
            return held, True
        _rate, _phases, why = self._aim(inputs, state.phase != "active")
        if why != "fuse_headroom" or not hold_headroom_ok(inputs):
            return inputs, False
        return held, True

    # --- observing ---

    def _observe(self, inputs: ExecInputs) -> list[dict[str, Any]]:
        events = self._observe_failed_calls(inputs)
        events += self._observe_claims(inputs)
        events += self._judge_effect(inputs)
        return events

    # --- entering ---

    def _try_start(self, inputs: ExecInputs) -> tuple[bool, list[dict[str, Any]]]:
        now = inputs.now
        blocker = self._blocker(inputs)
        if blocker is not None:
            quiet = blocker in ("nothing_to_do", "rearm", *_BUDGET_REASONS)
            return False, ([] if quiet else [_event(now, "not_started", blocker)])
        rate, phases, why = self._aim(inputs, True)
        if why is not None:
            return False, [_event(now, "not_started", why)]
        snapshot: dict[str, str] = {}
        restore_values: dict[str, Native] = {}
        replaced: dict[str, dict[str, Any]] = {}
        entities: dict[str, str] = {}
        device_id: str | None = None
        for role in self.control.roles:
            read = inputs.reads.get(role.name)
            if read is None or read.entity_id is None:
                continue
            entities[role.name] = read.entity_id
            device_id = device_id or read.device_id
            if not role.restored:
                continue
            value = _restore_value(role, read.state, inputs.facts)
            if value is None:
                return False, [_event(now, "not_started", f"no_restore_value:{role.name}", read=read.state)]
            snapshot[role.name] = read.state or ""
            restore_values[role.name] = value
            if role.restored_below is not None and value == role.restored_below[1] and _restore_value(
                replace(role, restored_below=None), read.state, inputs.facts
            ) != value:
                replaced[role.name] = {"found": read.state, "restored_as": value}
        action = inputs.action
        assert action is not None
        house, behind = self._grid_terms(inputs, action, phases)
        self.state = replace(
            self.state, priming=bool(self.state.unsure and self.control.prime), wrote={}, unshown=(), settle={},
            settle_until=None, settle_misses=0, handed_command={},
            # A command seen altered belongs to the action it was seen in; left standing, the next action's own
            # command read its fallback before it read back and was taken for the old one ended (issue 44).
            altered=None,
        )
        self.state = replace(
            self.state, phase="active", brand=self.control.brand, action=action, rate_kw=rate,
            target=self._wanted(action, rate, restore_values, phases, house_kw=house, behind=behind),
            snapshot=snapshot, house_kw=house, phase_behind_kw=behind, phase_was_behind_kw=None,
            restore_values=restore_values,
            entities=entities, device_id=device_id, snapshot_at=now, entered_at=now, rate_changed_at=now,
            watchdog_at=now, sent=(), renew=(), reason=None, given_up=(), management_unknown_since=None, written=(),
            covered_at=None, peak_low_since=None, lead=(), phase_kw=phases, phase_bad=(), phase_judged_at=None,
            phase_was_kw=None, phase_raised_at=None, phase_over=0, phase_over_at=None, leaving=None,
        )
        self._watch(inputs, action, rate)
        # A new holding follows the surplus by its own raises, never held back by an earlier one's.
        self._surplus_raised_at = None
        detail: dict[str, Any] = {} if phases is None else {"phase_kw": list(phases)}
        events = [_event(now, "enter", action, rate_kw=rate, snapshot=snapshot, **detail)]
        # A value found that is handed back as something else (`Role.restored_below`): said in the change log.
        events += [_event(now, "restore_replaced", name, **row) for name, row in replaced.items()]
        return True, events

    @staticmethod
    def _leaving(state: ExecState, action: str) -> str | None:
        """What `ExecState.leaving` is after a change of action to `action`: the action left where the fuse hands
        that one back and not the new one; kept over a further change while its stop has not read back."""
        if action in _FUSE_HANDED_BACK:
            return None
        return state.action if state.action in _FUSE_HANDED_BACK else state.leaving

    def _left(self, inputs: ExecInputs, ops: list[Op]) -> None:
        """The action left is left for good (`ExecState.leaving`) once the running action has no write still awaited
        and owes none but a renewal: the change, and with it the stop, has read back."""
        state = self.state
        if state.leaving is None or state.phase != "active" or ops or state.pending is not None or state.in_flight:
            return
        owed = self._next_role(state, inputs)
        if owed is None or owed in state.renew:
            self.state = replace(state, leaving=None)

    def _retarget(self, inputs: ExecInputs) -> list[dict[str, Any]]:
        """A new action, a new rate past the hysteresis, or a watchdog to renew."""
        now = inputs.now
        state = self.state
        action = inputs.action
        assert action is not None
        rate, phases, why = self._aim(inputs, False)
        if why is not None:
            return self._begin_restore(now, why)
        if self._probing(inputs):
            # The expiry test: the command stands as written, nothing renews it and nothing changes it.
            if state.renew:
                self.state = state = replace(state, renew=())
            return self._silence(now)
        events = self._end_priming(inputs, action)
        state = self.state
        if action != state.action and self.control.slow and state.rate_changed_at is not None and (
            (now - state.rate_changed_at).total_seconds() < self.control.min_change_s
        ):
            # A slow control (a cloud) changes its action no sooner than its own minimum: the plan's next look asks again.
            return events
        sale = state.action == ACTION_EXPORT_DISCHARGE
        if action != state.action and state.action != ACTION_GRID_CHARGE and (
            (action == ACTION_HOLD and not hold_headroom_ok(inputs, from_sale=sale))
            or (action == ACTION_EXPORT_DISCHARGE and not self._sale_headroom_ok(inputs))
        ):
            # A change into a hold or a sale from an action in which the battery may cover the house is held to that
            # action's start rule: the cover the battery gives now must not come off a phase that cannot carry it.
            # Handed back (plain self-consumption) instead. A sale covers the house and the cars behind the meter
            # before it exports, so a sale into a hold is judged too (on a plant known to spread a sale evenly over
            # three phases, a third of it on each: `cover_a`). Only from a grid charge is the change made directly:
            # ending a charge only frees room.
            return events + self._begin_restore(now, "headroom_too_small")
        if action != state.action:
            house, behind = self._grid_terms(inputs, action, phases)
            target = self._wanted(action, rate, state.restore_values, phases, house_kw=house, behind=behind)
            unresolved = self.control.unresolved(target)
            if unresolved is not None:
                # A value that depends on a reading gone missing (the rating, the SoC) is never written as it stands.
                return events + self._begin_restore(now, unresolved)
            renew, watchdog_at = self._renew_on_change(state, target, now)
            self.state = replace(
                state, action=action, rate_kw=rate,
                target=target,
                house_kw=house, phase_behind_kw=behind, phase_was_behind_kw=None,
                sent=(), renew=renew, rate_changed_at=now, watchdog_at=watchdog_at, covered_at=None,
                peak_low_since=None,
                lead=self._lead(state.action, state.target, target), phase_kw=phases, phase_bad=(),
                leaving=self._leaving(state, action),
                phase_judged_at=None, phase_was_kw=None, phase_raised_at=None, phase_over=0, phase_over_at=None,
                # The runaway's grace counts from the charge's own start.
                entered_at=now if phases is not None else state.entered_at,
            )
            self._release_unset()
            self._watch(inputs, action, rate)
            self._surplus_raised_at = None
            detail: dict[str, Any] = {} if phases is None else {"phase_kw": list(phases)}
            return [_event(now, "change", action, rate_kw=rate, **detail)]
        if phases is not None and state.phase_kw is not None:
            events += self._retarget_phases(inputs, rate, phases)
        elif action in (ACTION_GRID_CHARGE, ACTION_EXPORT_DISCHARGE) and not (
            action == ACTION_GRID_CHARGE and self.control.fixed_charge
        ):
            since = (now - (state.rate_changed_at or now)).total_seconds()
            down = rate < state.rate_kw - RATE_TOLERANCE_KW
            up = rate >= state.rate_kw + RATE_STEP_KW and since >= RATE_UP_DWELL_S
            if down and action == ACTION_EXPORT_DISCHARGE and self._sale_step_too_large(inputs, rate):
                return events + self._begin_restore(now, "headroom_too_small")
            if down or up:
                house, _behind = self._grid_terms(inputs, action, None)
                target = self._wanted(action, rate, state.restore_values, house_kw=house)
                unresolved = self.control.unresolved(target)
                if unresolved is not None:
                    return events + self._begin_restore(now, unresolved)
                self.state = replace(
                    state, rate_kw=rate, target=target, sent=(), rate_changed_at=now, house_kw=house,
                )
                self._watch(inputs, action, rate)
                events.append(_event(now, "rate", action, rate_kw=rate, was_kw=state.rate_kw))
        events += self._follow_surplus(inputs)
        events += self._renew_block(inputs)
        return events + self._renewal(inputs)

    # --- what it shows ---

    def as_dict(self) -> dict[str, Any]:
        """For the diagnostics: the state as stored, with what is kept in memory only (`ExecState.unread_own_dict`)."""
        return {
            "state": self.state.as_dict() | self.state.unread_own_dict(),
            "ledger": self.ledger.as_dict(),
            "monitor": self.monitor.as_dict(),
        }
