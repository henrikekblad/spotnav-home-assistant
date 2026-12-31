"""One look of the battery control: what runs now in its order (a withdrawn takeover, a test action, the verification,
control or the release, then the export limit and the shadow), the slot control runs and the hand-back after looks that
failed."""

from __future__ import annotations

import contextlib
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .. import gate
from ..commands import ACTION_CURTAIL_EXPORT, BrandControl, control_for, fixed_rate_kw
from ..executor import Executor, StepResult, own_state, preview, taken_over
from ..plan_model import ACTION_EXPORT_DISCHARGE, ACTION_GRID_CHARGE, ACTION_HOLD, ACTION_SELF_CONSUME
from ..plan_shadow import PlannedSlot, slot_or_tail
from ..runtime import read_role_reads
from . import by_hand
from .readings_wait import ReadingsWait
from .const import (
    FAILED_LOOKS_HAND_BACK,
    NOTE_AI_MODE_BACK,
    RULE_CHARGE_POWER_ENTITY,
    RULE_EXPORT_LIMIT_HELD,
    _PLAN_ACTIONS,
)

_LOGGER = logging.getLogger(__package__)  # the shell's one logger, whichever of its modules logs


class Look:
    """The look and what it runs. A mixin of `BatteryControl`, on its state."""

    if TYPE_CHECKING:
        # A Deye's time-of-use table (`tou.py`), on the same `BatteryControl` (seen by the type checker only).
        def _tou_holds(self) -> bool: ...
        async def _async_tou_hand_back(self, reason: str) -> None: ...
        def _tou_kick(self, now: datetime, options: gate.Options) -> None: ...

    # `BatteryControl`'s own, which this mixin works on.
    hass: HomeAssistant
    _by_hand_told: bool
    ai_reminder_owed: bool
    executor: Executor | None
    export_executor: Executor | None
    phase_wait: ReadingsWait
    #: The plan's slot the last look ran on (`plan_shadow.slot_or_tail`).
    _running_slot: PlannedSlot | None = None

    # ---- one look

    async def async_look(self, now: datetime | None = None) -> None:
        """One look (see the module). Never raises into the site."""
        if self._closed or not self._started:
            return
        async with self._lock:
            now = now or dt_util.now()
            try:
                await self._async_look(now)
            except Exception:  # noqa: BLE001 - the battery control must never disturb the site; it looks again
                self._look_failed("look")
                self._failed_looks += 1
                if self._failed_looks >= FAILED_LOOKS_HAND_BACK:
                    await self._async_hand_back_after_failures(now)
            else:
                self._failed_looks = 0

    async def _async_hand_back_after_failures(self, now: datetime) -> None:
        """Looks keep failing while SpotNav may hold the plant: hand back what it holds on the fewest reads (one
        step per look), so a part that keeps raising cannot leave a command standing."""
        if not self._holds_anything():
            return
        self.trial = None
        with contextlib.suppress(Exception):
            self._end_verification(now)
        try:
            if self.executor is not None and self._holding(self.executor):
                await self._async_step(
                    self.executor, self._minimal_inputs(now, self.executor, "look_failed"), allowed=False
                )
            if self.export_executor is not None and self._holding(self.export_executor):
                await self._async_export_raw(now, self.export_executor, None, stopping="look_failed", allowed=False)
        except Exception:  # noqa: BLE001 - tried again at the next failed look
            self._look_failed("hand_back_after_failures")

    @staticmethod
    def _holding(executor: Executor) -> bool:
        return executor.state.phase in ("active", "restoring") or executor.state.holds_snapshot

    def _holds_anything(self) -> bool:
        return self._tou_holds() or any(
            executor is not None and self._holding(executor) for executor in (self.executor, self.export_executor)
        )

    def _look_failed(self, kind: str) -> None:
        if kind in self._look_failures:
            _LOGGER.debug("SpotNav battery control: the %s failed again", kind, exc_info=True)
            return
        self._look_failures.add(kind)
        _LOGGER.warning("SpotNav battery control: the %s failed; it is tried again at each look", kind, exc_info=True)

    async def _async_look(self, now: datetime) -> None:
        self._look_id += 1
        # The facts first: the brand read decides shadow only's default (`shadow_default`).
        self.facts = self._read_facts()
        self._ha_down_setup_look()
        self._grandfather_running()
        self._void_blocked_passes()
        options = self.options()
        self._note_key(now)
        await self._async_read_sources(now)
        self._transitions(options, now)
        self._preheat_look(now, options)
        trial = self.trial
        withdrawn = self._takeover_withdrawn(options)
        if trial is not None and (
            now >= trial.until or not self._trial_allowed(trial, options) or (withdrawn and not trial.export)
        ):
            self._log([{"at": now.isoformat(), "kind": "trial_ended", "reason": trial.action}])
            self.trial = trial = None
        if self._start_wait():
            await self._async_start_wait_look(now, options)
            return
        # The battery.
        if withdrawn:
            # The person withdrew the acknowledgement after SpotNav took the plant over from AI mode: handed back,
            # and nothing more until AI mode is seen again or the acknowledgement is given again.
            if self.verification is not None and not self.verification.done:
                self._end_verification(now)
            await self._async_release(now, "ai_takeover_withdrawn")
        elif trial is not None and not trial.export:
            self._plan_wrote = None  # what is held is no longer the plan's alone
            await self._async_battery_step(now, self._trial_slot(now, trial, options), allowed=True)
        elif self.verification is not None and not self.verification.done:
            if options.writes or (self._hw_run and options.enabled):
                # A person's hardware test runs under shadow only too (as a forced test action does); never without
                # the opt-in.
                await self._async_verify(now)
            else:
                self._end_verification(now)
                await self._async_release(now, "disabled")
        else:
            state = self.state(options)
            if state == "on":
                aside = self._plan_aside(now, options)
                slot = None if aside else self._control_slot(now, options)
                self._credit_plan(await self._async_battery_step(now, slot, allowed=True, plan=True), now)
            else:
                self._plan_wrote = None
                await self._async_release(now, "shadow_only" if state == "shadow_only" else f"control_{state}")
            if options.writes and trial is None:
                await self._async_maybe_verify(now, options)
        # A Deye's time-of-use table (`tou.py`; never beside a routine or a test action, which judge the battery): its
        # own task under its own lock, so its paced writes never hold this look's lock.
        self._tou_kick(now, options)
        # The export limit: its own switch and gates (`export_shell.py`), whatever the battery's options say.
        if trial is not None and trial.export:
            await self._async_export_step(now, ACTION_CURTAIL_EXPORT, allowed=True)
        else:
            await self.export.async_look(now, options)
        if options.enabled and options.shadow_only:
            self._shadow_look(now, options)
        self._note_stopped(now)
        await self._async_save()
        if self._by_hand_told and not self._holds_anything():
            self._by_hand_told = False
            by_hand.clear(self.hass, self.site.entry_id)

    def _start_wait(self) -> bool:
        """Whether the start-up wait runs (`runtime.START_GRACE`): right after a start a battery planner may not show
        its states yet, so neither the write path nor the verification starts; only hand-backs are written. Without
        the site's battery shadow (never in a running site) there is none to wait for."""
        battery_shadow = getattr(self.site, "battery_shadow", None)
        start_wait = getattr(battery_shadow, "start_wait", None)
        return bool(start_wait()) if callable(start_wait) else False

    async def _async_start_wait_look(self, now: datetime, options: gate.Options) -> None:
        """A look during the start-up wait: whatever is held is handed back, nothing else is written."""
        if self.verification is not None and not self.verification.done:
            self._end_verification(now)
        await self._async_release(now, "start_wait")
        await self._async_export_release(now, "start_wait")
        self.waiting_for = "start_wait" if self.state(options) in ("waiting", "on") else None
        if options.enabled and options.shadow_only:
            self._shadow_look(now, options)
        self._note_stopped(now)
        await self._async_save()

    def _preheat_look(self, now: datetime, options: gate.Options) -> None:
        """The preheating line (`preheat.PreheatWatch`) while SpotNav runs the battery; logged when it shows or
        clears. Read only: nothing is written to the heater."""
        controlling = self.state(options) in ("on", "verifying") or self.trial is not None
        change = self.preheat.look(now, self.facts, controlling)
        if change is not None:
            self._log([{"at": now.isoformat(), "kind": f"preheat_{change[0]}", "reason": change[1],
                        "cell_c": self.facts.cell_temperature_c}])

    def _takeover_withdrawn(self, options: gate.Options) -> bool:
        return self.took_from_ai and not options.ai_takeover_ack

    def _note_stopped(self, now: datetime) -> None:
        """Control stopped running (out of on or verifying, a test action ended) on a plant SpotNav took over from its
        own optimiser: the reminder to set AI mode again, whatever the path (turned off, back to shadow only, a failed
        check, a firmware change, the acknowledgement withdrawn)."""
        options = self.options()
        running = not self._takeover_withdrawn(options) and (
            self.trial is not None or self.state(options) in ("on", "verifying")
        )
        control = control_for(self.facts.control_brand)
        in_ai_mode = control is not None and taken_over(self.facts, control)
        if control is not None and control.takeover_keeps_mode:
            # The optimiser was never turned off (an Emaldo box's planner): nothing to set again, no reminder owed.
            self.ai_reminder_owed = False
            self._running = running
            return
        if self._running and not running and self.took_from_ai:
            if in_ai_mode:
                # Still in AI mode (a takeover whose write never showed, only watched yet): nothing to set again
                # now, but the reminder is owed should that write land and be turned off again.
                self.ai_reminder_owed = True
            else:
                self._add_note(NOTE_AI_MODE_BACK, now)
        elif self.ai_reminder_owed and not running and self.took_from_ai:
            executor = self.executor
            watched = executor is not None and (bool(executor.state.late) or self._holding(executor))
            # The write landed and was handed back: the plant is out of AI mode by SpotNav's doing. Only on a mode
            # that is read (an unread one says nothing); one that reads AI mode again ends it in `_transitions`. A
            # mode the person chose meanwhile is theirs: the reminder is dropped, never said about it.
            if not watched and not in_ai_mode and self.facts.management.state != "unknown":
                self.ai_reminder_owed = False
                if control is not None and self._mode_left_by_spotnav(control):
                    self._add_note(NOTE_AI_MODE_BACK, now)
        if running or not self.took_from_ai:
            self.ai_reminder_owed = False
        self._running = running

    def _mode_left_by_spotnav(self, control: BrandControl) -> bool:
        """Whether every mode setting the plant shows reads one SpotNav set: the one its own write runs in
        (`BrandControl.own_states`) or the one its release lands in (the mode rule's `free`: Remote EMS off lands in
        Maximum Self Consumption). A mode the person chose reads neither."""
        settings = self.facts.management.settings
        seen = False
        for rule in control.adapter.modes:
            if rule.label not in settings:
                continue
            state = settings[rule.label]
            if state is None or not (state in rule.free or own_state(self.facts.management, control, rule.label, state)):
                return False
            seen = True
        return seen

    def _transitions(self, options: gate.Options, now: datetime) -> None:
        """The opt-in turned on (blocks lifted, a failed check forgotten so it runs again, the reminder dropped) or
        off; the plant seen in AI mode again (the reminder done, the takeover forgotten)."""
        if options.enabled and not self._enabled_seen:
            for executor in (self.executor, self.export_executor):
                if executor is not None:
                    executor.reset()
            key = self.firmware_key()
            if gate.report_status(self.reports.get(key)) == "failed":
                # The check runs again; what passed before this failure is not trusted meanwhile.
                self.reports.pop(key, None)
                self.carry_after = now.isoformat()
            self.notes = [note for note in self.notes if note.get("code") != NOTE_AI_MODE_BACK]
            self._log([{"at": now.isoformat(), "kind": "enabled", "reason": "opt_in"}])
        elif not options.enabled and self._enabled_seen:
            self._log([{"at": now.isoformat(), "kind": "disabled", "reason": "opt_out"}])
        self._enabled_seen = options.enabled
        control = control_for(self.facts.control_brand)
        executor = self.executor
        handed_back = executor is None or (executor.state.phase in ("idle", "blocked") and not executor.state.holds_snapshot)
        if control is not None and handed_back and taken_over(self.facts, control):
            # The person set AI mode again (not a takeover still being written): the reminder is done, and the plant
            # is no longer SpotNav's takeover. Unless a write of the takeover that never showed may still land
            # (`ExecState.late`): it would take the plant out of AI mode after all, and is then handed back to Maximum
            # Self Consumption, so the takeover is remembered for as long as that write is watched.
            self.notes = [note for note in self.notes if note.get("code") != NOTE_AI_MODE_BACK]
            if executor is None or not executor.state.late:
                self.took_from_ai = False
                self.ai_reminder_owed = False

    async def _async_release(self, now: datetime, reason: str) -> None:
        """Hand back whatever the battery's executor holds, or a write of its that landed late (`ExecState.late`); only
        restores are written."""
        executor = self.executor
        self._plan_wrote = None
        # Control left "on": a wait for the phase readings told in Repairs ends with it.
        self.phase_wait.stop(self.hass)
        if executor is None or not (self._holding(executor) or executor.state.late):
            return
        await self._async_step(executor, self._hand_back_inputs(now, executor, reason), allowed=False)

    async def _async_export_release(self, now: datetime, reason: str) -> None:
        executor = self.export_executor
        if executor is None or not (self._holding(executor) or executor.state.late):
            return
        await self._async_export_raw(now, executor, None, stopping=reason, allowed=False)

    async def _async_battery_step(
        self, now: datetime, slot: tuple[str, float, datetime | None] | None, *, allowed: bool, plan: bool = False,
    ) -> StepResult | None:
        executor = self._control_executor()
        if executor is None:
            return None
        return await self._async_step(
            executor, self.inputs(now, executor.control, slot=slot, plan=plan), allowed=allowed
        )

    # ---- shadow only

    def _shadow_look(self, now: datetime, options: gate.Options) -> None:
        """While shadow only: what control would do now (`executor.preview`), logged when it changes."""
        control = control_for(self.facts.control_brand, self.hold_variant())
        if control is None:
            return
        # As control would run it: the recipe variant of the loaded integration release (`recipe_name`), and the
        # brand's targets per phase where they are there and verified.
        host: Any = self  # `BatteryControl`, whose executor's recipe this is (`per_phase.py`)
        control = control.with_recipe(host.recipe_name(control)).with_phases(self._phased_wanted())
        allowed = _PLAN_ACTIONS | ({ACTION_EXPORT_DISCHARGE} if options.allow_sell else set())
        slot, why = gate.restricted(
            self._merged_slot(now), allowed, self._charge_limits(now, options, phased=control.phased)[0],
            self._export_cap_kw(), self._fixed_charge_kw(), hold_charges=self._hold_charges(),
        )
        action = None if slot is None else slot[0]
        if action in (None, ACTION_SELF_CONSUME):
            seen = None
            signature: tuple[Any, ...] = (action, None, why)
        else:
            assert slot is not None
            seen = preview(control, self.inputs(now, control, slot=slot))
            signature = (action, seen.blocker, why, tuple((op.role, op.value) for op in seen.writes))
        if signature == self._would_do:
            return
        self._would_do = signature
        self._log([{
            "at": now.isoformat(), "kind": "would_do", "reason": action or "nothing", "why": why,
            "blocker": None if seen is None else seen.blocker,
            "rate_kw": None if slot is None else slot[1],
            "writes": [] if seen is None else [op.as_dict() for op in seen.writes],
        }])

    # ---- what control runs

    def _merged_slot(self, now: datetime) -> tuple[str, float, datetime | None] | None:
        """The plan's running slot with the hold for the car (`gate.merged_action`)."""
        control = control_for(self.facts.control_brand)
        # A slow control (a cloud) runs planned actions only: no hold for a car, which comes and goes in minutes.
        hold_requested = self.site.battery_shadow.hold_requested() and not (control is not None and control.slow)
        return gate.merged_action(self._plan_now(now), hold_requested)

    def _fixed_charge_kw(self) -> float | None:
        """The rate a plant charges at when the recipe cannot set it (`commands.fixed_rate_kw`), `None` otherwise."""
        control = control_for(self.facts.control_brand)
        return None if control is None else fixed_rate_kw(control, self.facts)

    def _hold_charges(self) -> bool:
        """Whether a hold on this plant may itself charge from the grid at its fixed rate: a role whose absence lets it
        (`BrandControl.hold_charges_without`) is not found."""
        control = control_for(self.facts.control_brand)
        if control is None or not control.hold_charges_without:
            return False
        reads = read_role_reads(self.hass, self.site.config, control)
        return any((read := reads.get(name)) is None or not read.found for name in control.hold_charges_without)

    def _control_slot(self, now: datetime, options: gate.Options) -> tuple[str, float, datetime | None] | None:
        report = self.control_report()
        needs_charge, needs_sale = self._export_needs()
        allowed = self._supported(gate.allowed_actions(
            report, options, export_needs_charge=needs_charge, export_needs_sale=needs_sale,
        ))
        fuse_cap, caps = self._charge_limits(now, options)
        cap = self._within_charge_power(fuse_cap)
        if caps is None and gate.charge_by_phases(report):
            # The charge was shown only per phase: the balanced one is never run on that.
            allowed = allowed - {ACTION_GRID_CHARGE}
        merged = self._merged_slot(now)
        slot, why = gate.restricted(
            merged, allowed, cap, self._export_cap_kw(), self._fixed_charge_kw(), hold_charges=self._hold_charges(),
        )
        self._plan_charge_held = (
            slot is not None and slot[0] == ACTION_HOLD and merged is not None and merged[0] == ACTION_GRID_CHARGE
        )
        if why == "grid_charge_cap" and cap is not None and (fuse_cap is None or cap < fuse_cap):
            why = RULE_CHARGE_POWER_ENTITY  # the battery's own charge power entity, not the fuse
        if slot is not None and slot[0] == ACTION_EXPORT_DISCHARGE and self._export_limit_held():
            # SpotNav's own export limit is not handed back yet: under it a sale could only cover the house, which
            # reads as a command without effect and would block every battery action. The sale waits (the battery
            # covers the house as in any other slot) and starts at the look that finds the limit handed back.
            slot, why = (ACTION_SELF_CONSUME, 0.0, slot[2]), RULE_EXPORT_LIMIT_HELD
        if why != self._restricted:
            # Logged when it changes: an action the report does not allow, or the grid charge cap.
            self._restricted = why
            if why is not None:
                self._log([{"at": now.isoformat(), "kind": "restricted", "reason": why,
                            "rate_kw": None if slot is None else slot[1]}])
        return slot

    def _export_limit_held(self) -> bool:
        """Whether SpotNav itself still holds the site's export limit: its own instance curtails, is handing the
        limit back, or keeps a value it could not write back (`restore_failed`). A limit a person or another system
        set is none of this: the instance holds nothing then."""
        export = self.export_executor
        return export is not None and self._holding(export)

    def _plan_now(self, now: datetime) -> tuple[str, float, datetime | None] | None:
        plan = self.site.battery_shadow.plan
        if self._plan_source is not None:
            wanted = self._plan_source(now)
        else:
            # A plan made in a quarter hour's last minute starts at the next one: the slot running until then goes on.
            slot = slot_or_tail(plan.plan, now, self._running_slot)
            self._running_slot = slot
            wanted = None if slot is None else (slot.action, abs(slot.battery_kw), slot.end)
        if wanted is not None and wanted[0] == ACTION_EXPORT_DISCHARGE and not plan.may_sell(now):
            # What a sold kWh earns is not known (an all-in price): the battery never sells, whatever the plan says.
            return (ACTION_SELF_CONSUME, 0.0, wanted[2])
        return wanted
