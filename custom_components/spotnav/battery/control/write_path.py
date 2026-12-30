"""The battery control's write path: one step of an executor with its state stored before its writes, each write as a
service call behind the gate, the hand-back stepped until it ends or its deadline, and the same for the export limit's
instance."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..commands import service_call
from ..emaldo_mqtt import publish_call, publish_failed
from ..executor import ExecInputs, Executor, Op, StepResult, taken_over
from . import safety
from .const import HAND_BACK_DEADLINE_S, HAND_BACK_LOOK_S
from . import follow, readings_wait
from .io import _async_service, _error_text, _failure, resolve_follows_max

_LOGGER = logging.getLogger(__package__)

#: The roles written with Home Assistant's own entity services (`commands.service_call`): a call to an unavailable
#: entity of these is skipped without an error.
_ENTITY_METHODS = frozenset({"number", "select", "switch", "button"})  # the shell's one logger, whichever of its modules logs


class WritePath:
    """The steps, the writes and the hand-back. A mixin of `BatteryControl`, on its state."""

    # `BatteryControl`'s own, which this mixin works on.
    hass: HomeAssistant
    _started: bool
    _uids: dict[str, list[str]]
    executor: Executor | None
    export_executor: Executor | None
    phase_wait: readings_wait.ReadingsWait
    #: The entities said unavailable (`_entity_unavailable`) and not written since: said once, not at every look.
    _unavailable_said: frozenset[str] = frozenset()

    if TYPE_CHECKING:
        def _log(self, events: Any) -> None: ...

    async def async_tick(self, now: datetime | None = None, *, stopping: str | None = None) -> StepResult | None:
        """One look of control as it runs the plan: refused unless control is on (the routine passed)."""
        self._look_id += 1
        options = self.options()
        self._require(self.state(options) == "on", "Battery control")
        now = now or dt_util.now()
        if stopping is None:
            await self.export.async_look(now, options)
        else:
            await self._async_export_step(now, None, stopping=stopping, allowed=True)
        executor = self._control_executor()
        if executor is None:
            return None
        slot = None if stopping is not None else self._control_slot(now, options)
        return await self._async_step(
            executor, self.inputs(now, executor.control, stopping=stopping, slot=slot, plan=stopping is None),
            allowed=True
        )

    async def async_export_tick(self, now: datetime | None = None, *, stopping: str | None = None) -> StepResult | None:
        """One look of the export limit as its own switch and gates run it (`ExportShell.async_look`; a `stopping`
        hands it back). Refused unless they allow writing."""
        self._require(self.export.state() == "on", "The export limit")
        now = now or dt_util.now()
        if stopping is not None:
            return await self._async_export_step(now, None, stopping=stopping, allowed=True)
        await self.export.async_look(now, self.options())
        return None

    async def _async_export_step(
        self, now: datetime, action: str | None, *, stopping: str | None = None, allowed: bool
    ) -> StepResult | None:
        executor = self._export_executor()
        if executor is None:
            return None
        return await self._async_export_raw(now, executor, action, stopping=stopping, allowed=allowed)

    async def _async_export_raw(
        self, now: datetime, executor: Executor, action: str | None, *, stopping: str | None, allowed: bool
    ) -> StepResult:
        if stopping is not None or not allowed:
            inputs = self._export_hand_back_inputs(now, executor, stopping)
        else:
            inputs = self.export_inputs(now, executor.control, stopping=stopping, action=action)
        inputs, allowed = self._gated(inputs, allowed, export=True)
        result = executor.step(inputs)
        self._log(result.events)
        self._follow_renames()
        if result.persist_first:
            await self._async_save()
        self._export_failed, self._export_timed_out = await self._async_writes(result, executor, allowed=allowed)
        await self._async_save()
        return result

    async def _async_export_until_handed_back(self, reason: str) -> None:
        executor = self.export_executor
        assert executor is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + HAND_BACK_DEADLINE_S
        stopping: str | None = reason
        while True:
            result = await self._async_export_raw(dt_util.now(), executor, None, stopping=stopping, allowed=False)
            stopping = None if executor.state.phase == "restoring" else stopping
            if executor.state.phase in ("idle", "blocked") or loop.time() >= deadline:
                return
            await asyncio.sleep(0 if result.ops else HAND_BACK_LOOK_S)

    def _export_writes_today(self, now: datetime) -> int:
        executor = self.export_executor
        if executor is None or executor.state.day != now.date().isoformat():
            return 0
        return executor.state.writes_today

    # ---- writes

    def _writes_allowed_now(self, *, export: bool = False) -> bool:
        """Whether the options as stored now still allow a write that is not a hand-back (read again before every
        step: the entry can change while a look waits on a write). `export`: for the export limit, whose own switch
        and gates decide (`ExportShell.state`), or a test action of its own."""
        options = self.options()
        trial = self.trial
        if export:
            return self.export.state(options) == "on" or (
                trial is not None and trial.export and self._trial_allowed(trial, options)
            )
        return (
            options.writes or (trial is not None and self._trial_allowed(trial, options))
            or (self._hw_run and options.enabled)
        )

    def _gated(self, inputs: ExecInputs, allowed: bool, *, export: bool = False) -> tuple[ExecInputs, bool]:
        """A step the options no longer allow, or one during the start-up wait, becomes a hand-back."""
        if allowed and self._start_wait():
            return replace(
                inputs, stopping=inputs.stopping or "start_wait", action=None, rate_kw=0.0, slot_end=None
            ), False
        if not allowed or self._writes_allowed_now(export=export):
            return inputs, allowed
        return replace(
            inputs, stopping=inputs.stopping or "options_changed", action=None, rate_kw=0.0, slot_end=None
        ), False

    async def _async_step(self, executor: Executor, inputs: ExecInputs, *, allowed: bool) -> StepResult:
        inputs, allowed = self._gated(inputs, allowed)
        self._observe_response(inputs.now, inputs.facts.power_kw, inputs.battery_age_s)
        before = executor.state
        result = executor.step(inputs)
        self._failed = self._timed_out = ()
        self._log(result.events)
        readings_wait.look_step(self, inputs, result.events)
        # Where the registry has what was just taken, before the snapshot is stored and anything is written.
        self._follow_renames()
        self._log_expiry(executor, result.events)
        try:
            safety.watch(self, executor, inputs, result.events)
        except Exception:  # noqa: BLE001 - words only: never in the way of the step's writes
            safety.failed(self)
        if any(event["kind"] == "enter" for event in result.events) and taken_over(inputs.facts, executor.control):
            # Taken over from the plant's own optimiser: turning control off reminds the person to set it again.
            self.took_from_ai = True
            self.ai_reminder_owed = False
        self._withdraw_per_phase(result, inputs.now)
        if result.persist_first:
            # The snapshot is on disk before the first write, so a crash in between still restores it.
            await self._async_save()
        self._failed, self._timed_out = await self._async_writes(result, executor, allowed=allowed)
        self._note_step(before, executor, inputs, result, self._failed)
        await self._async_save()
        return result

    def _follow_renames(self) -> None:
        """Every held entity that was renamed is held under its new id from now on (`follow.py`), and where the
        registry has each held entity is noted. Before a look's reads, and after a step that took new ones. Rows of
        entities no executor holds are dropped only once the start is done: before that, the export limit's executor
        may not be made from the store yet, and its row is what follows a rename made while the site was not loaded."""
        renamed = follow.follow(self.hass, (self.executor, self.export_executor), self._uids, prune=self._started)
        for old, new in renamed:
            _LOGGER.info("SpotNav battery control: %s is now %s; what was held under it is handed back there", old, new)
            self._log([{"at": dt_util.now().isoformat(), "kind": "renamed", "reason": new, "was": old}])

    async def _async_until_handed_back(self, reason: str) -> None:
        executor = self.executor
        assert executor is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + HAND_BACK_DEADLINE_S
        stopping: str | None = reason
        while True:
            now = dt_util.now()
            result = await self._async_step(executor, self._hand_back_inputs(now, executor, stopping), allowed=False)
            stopping = None if executor.state.phase == "restoring" else stopping
            if executor.state.phase in ("idle", "blocked") or loop.time() >= deadline:
                return
            await asyncio.sleep(0 if result.ops else HAND_BACK_LOOK_S)

    async def _async_writes(
        self, result: StepResult, executor: Executor, *, allowed: bool
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """A step's writes in order: the roles not taken (the next look's `failed`), and those of them whose call was
        given up on (its `timed_out`)."""
        failed: list[str] = []
        timed_out: list[str] = []
        for op in result.ops:
            why = await self._async_write(op, executor, allowed=allowed)
            if why is not None:
                failed.append(op.role)
                if why == "call_timeout":
                    timed_out.append(op.role)
        return tuple(failed), tuple(timed_out)

    def _entity_unavailable(self, op: Op, method: str) -> bool:
        """Whether this write is an entity service's (`number.set_value` on a `number`, `_ENTITY_METHODS`) to an entity Home Assistant
        has as unavailable now: one the call would skip in silence."""
        entity_id = op.entity_id
        if method not in _ENTITY_METHODS or not isinstance(entity_id, str) or entity_id.split(".", 1)[0] != method:
            return False
        state = self.hass.states.get(entity_id)
        return state is not None and state.state == STATE_UNAVAILABLE

    async def _async_write(self, op: Op, executor: Executor, *, allowed: bool) -> str | None:
        """One write; why it was not taken (refused, or the service call raised or was given up on: the executor
        counts it as not taken), `None` when it was. A write that is not a restore is refused unless the caller's
        gate allows it: a hand-back never is."""
        if not op.restore and not allowed:
            _LOGGER.warning("SpotNav battery control: a write of %s was refused by the gate", op.role)
            self._log([{"at": dt_util.now().isoformat(), "kind": "refused", "reason": op.role}])
            return "refused"
        role = executor.control.role(op.role)
        resolved = resolve_follows_max(self.hass, op)
        if resolved is None:
            _LOGGER.warning("Battery control: %s shows no maximum to follow; it was not written", op.role)
            return "service_failed"
        op = resolved
        if self._entity_unavailable(op, str(role.method)):
            # Home Assistant skips an entity service's call to an unavailable entity without an error: the write would
            # read as taken and only its read-back would fail. Said as what it is, once while it stays so, and not
            # taken.
            if op.entity_id not in self._unavailable_said:
                self._unavailable_said = self._unavailable_said | {str(op.entity_id)}
                _LOGGER.warning(
                    "Battery control: %s (%s) is unavailable in Home Assistant; %s was not written",
                    op.entity_id, op.role, op.method,
                )
                self._log([{"at": dt_util.now().isoformat(), "kind": "entity_unavailable", "reason": op.role,
                            "entity_id": op.entity_id}])
            return "service_failed"
        if op.entity_id in self._unavailable_said:
            self._unavailable_said = self._unavailable_said - {str(op.entity_id)}
        domain, service = op.method, "no call"
        data: dict[str, Any] | None = None
        try:
            if role.method == "publish":
                # An Emaldo box's table, published to its own command topic (`emaldo_mqtt.py`).
                domain, service, data = publish_call(self.hass, op.entity_id, op.value)
            else:
                domain, service, data = service_call(
                    op.method, op.entity_id, op.value, device_id=op.device_id,  # type: ignore[arg-type]
                    services=role.services, watchdog_s=executor.watchdog_s, device_field=role.device_field,
                    duration=role.lease, power_field=role.power_field,
                    duration_field=role.duration_field, call=role.call,
                )
            await _async_service(self.hass, domain, service, data)
        except Exception as err:  # noqa: BLE001 - any error (a Modbus library's too, a call given up on) is a write
            # not taken; the state must still be stored and a stop or unload must still hand back.
            if role.method == "publish":
                # The Emaldo box's mirror does not wait for this publish's answer.
                publish_failed(self.hass, op.entity_id, data)
            # A role the integration keeps before its own direct write is judged by its read-back (`Role.sent_by`):
            # its failed call is no finding of its own.
            _LOGGER.log(
                logging.INFO if role.sent_by is not None else logging.WARNING,
                "Battery control: %s.%s for %s failed: %s", domain, service, op.role, _error_text(err),
            )
            self._log([{"at": dt_util.now().isoformat(), "kind": "service_failed", "reason": op.role,
                        "error": _error_text(err)}])
            return _failure(err)
        return None
