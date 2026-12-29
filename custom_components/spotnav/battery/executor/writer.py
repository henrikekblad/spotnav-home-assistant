"""The executor's writes, one role a look: whether a role already reads what is wanted, the day's write caps
(`write_class`, `write_caps`), the write itself with its claim in the ledger, and how long it may take to read back
(`Role.readback_s`)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from ..commands import BrandControl, Native, Role, reading
from ..ledger import READBACK_DEADLINE_S, same
from .const import FUSE_AWAIT_S, IDLE_WAKE_S
from .helpers import _for_fuse, _writes_today
from .state import ExecInputs, ExecState, Op, RoleRead
from .values import _tolerance, restore_order


class Writer:
    """The writes. A mixin of `Executor`, on its state, control and ledger."""

    # `Executor`'s own, which this mixin works on.
    control: BrandControl
    answers_lost: tuple[str, ...]
    #: When each role idle until its switch takes the plant was first found idle while due (`_waits_awake`).
    _wake_since: dict[str, datetime]

    def _capped(self, state: ExecState, inputs: ExecInputs, name: str) -> bool:
        """Whether the day's write cap holds this write back (a restore, a peak cover and a watchdog renewal never
        are)."""
        if state.phase == "restoring" or self._covering(state, name) or name in state.renew:
            return False
        if self.control.role(name).write_class == "setpoint":
            # A setpoint written to 0 stops something: never held back.
            return self._setpoints_spent() and state.target.get(name) != 0.0
        return _writes_today(state, inputs) >= self._daily_cap

    def _satisfied(self, role: Role, wanted: Native, read: RoleRead | None, *, restoring: bool) -> bool:
        if role.method == "button":
            return role.name in self.state.sent
        state = None if read is None else read.state
        if restoring and role.idle_when and state in role.idle_when:
            return True
        snapshot = self.state.snapshot.get(role.name)
        never_written = role.name not in self.state.written
        if never_written and reading(role, state) is None and (
            restoring or wanted == self.state.restore_values.get(role.name)
        ):
            # Never written and no reading now (an entity that blinks unknown or unavailable): nothing SpotNav did to
            # undo, and no evidence it needs its snapshot written.
            return True
        if (
            snapshot is not None and state == snapshot and wanted == self.state.restore_values.get(role.name)
            and never_written
        ):
            # Never written and still as found (a never-set limit reads "unknown"): nothing to write back. A role
            # SpotNav wrote is restored by writing its snapshot and reading it back, whatever it reads now.
            return True
        if restoring and self._answer_owed(role):
            return False
        return bool(same(wanted, reading(role, state), None if read is None else _tolerance(role, read)))

    def _answer_owed(self, role: Role) -> bool:
        """In a hand-back after a restart, whether a role read by the device's answer (`Role.answer`) is written back
        whatever it reads (`HandBack._answers_lost`): until the hand-back's own request has been answered. The
        sensor's state alone proves only that some request was published, or what was saved before one."""
        return role.name in self.answers_lost and role.name not in self.state.confirmed

    def _progress(self, inputs: ExecInputs) -> list[Op]:
        state = self.state
        if state.phase not in ("active", "restoring") or state.pending is not None:
            return []
        restoring = state.phase == "restoring"
        if restoring and self._command_unread(inputs):
            return []
        state = self.state
        name = self._next_role(state, inputs)
        if restoring and name is not None and self._restore_unread(state, inputs, name):
            return []
        if name is None or self._capped(state, inputs, name) or (restoring and self._limit_waits(state, inputs, name)):
            return []
        if not restoring and self._waits_awake(state, inputs, name):
            return []
        role = self.control.role(name)
        value = state.target[name]
        entity_id = state.entities.get(name)
        read = inputs.reads.get(name)
        renew = tuple(item for item in state.renew if item != name)
        sent = state.sent if name in state.sent else (*state.sent, name)
        if restoring and role.method != "button":
            # A role written in a hand-back: a button after it in the order sends it, so one pressed before this
            # write (the role written again: a retry, a late value written back) is pressed again once it has read
            # back. What is written after the last press is otherwise never sent.
            order = self.control.enter_order if state.retake else restore_order(self.control, state.leaving or state.action)
            after = order[order.index(name) + 1:] if name in order else ()
            sent = tuple(item for item in sent if item not in after or self.control.role(item).method != "button")
        # A restore and a watchdog renewal are not counted: the renewal is the brand's dead-man, on a fixed timer
        # (`WATCHDOG_RENEW_S`, at most a few roles), never a change of the wanted state.
        renewing = self._is_renewal(state, name, role, value, read)
        counted = 0 if renewing or (restoring and not self.control.count_restores) else 1
        setpoint = role.write_class == "setpoint"
        writes = state.writes_today + (0 if setpoint else counted)
        setpoints = state.setpoint_writes_today + (counted if setpoint else 0)
        written = state.written if name in state.written else (*state.written, name)
        if not restoring and not renewing:
            state = replace(state, wrote=state.wrote | {name: value})
            if role.method != "button" and name not in state.unshown:
                state = replace(state, unshown=(*state.unshown, name))
        if role.method == "button":
            # A button has no read-back: pressed once per target; the monitor judges what it did. A renewal's press is
            # noted, so one whose call fails is pressed again (`Claims._observe_failed_calls`).
            out = (*state.press_out, name) if renewing and not restoring else state.press_out
            self.state = replace(state, sent=sent, renew=renew, writes_today=writes, written=written,
                                 setpoint_writes_today=setpoints, press_out=out)
        else:
            if entity_id is not None:
                claim = self.ledger.claim(entity_id)
                if name == self.control.command_role and claim is not None and claim.owned is not None:
                    self.renewal_owned[name] = claim.owned
                elif name == self.control.command_role and claim is not None and claim.owned is None:
                    pass  # a write over one still awaited keeps the value owned before it
                else:
                    self.renewal_owned.pop(name, None)
                wait = self._readback_s(state, name)
                if restoring and claim is not None and claim.owned is None and claim.intended == value:
                    # The same restore sent again while it is awaited (a near fuse): its read-back time stays the
                    # first send's, with a look or two for this one to show, so sending again never puts off the
                    # finding that the plant took none of them.
                    wait = min(wait, max((claim.deadline - inputs.now).total_seconds(), FUSE_AWAIT_S))
                self.ledger.intend(
                    entity_id, value, inputs.now, step=None if read is None else _tolerance(role, read), deadline_s=wait,
                )
            if self._fuse_hand_back() or (renewing and self._fast_renewal()):
                self.state = replace(state, in_flight=(*state.in_flight, name), sent=sent, renew=renew,
                                     writes_today=writes, written=written, setpoint_writes_today=setpoints)
            else:
                self.state = replace(state, pending=name, sent=sent, renew=renew, writes_today=writes, written=written,
                                     setpoint_writes_today=setpoints)
        return [Op(name, role.method, entity_id, value, device_id=state.device_id, restore=restoring)]

    def _waits_awake(self, state: ExecState, inputs: ExecInputs, name: str) -> bool:
        """Whether a role due now still reads idle as its switch was off (`Role.idle_when`) after the switch was
        written in this command: it is waited for, at most `IDLE_WAKE_S` from the first look that found it so, and
        then written as it is (and judged as any write not taken). Never in a hand-back, and not for a role already
        written in this command (a write again is judged by its read-back)."""
        role = self.control.role(name)
        read = inputs.reads.get(name)
        idle = bool(role.idle_when) and read is not None and read.state in role.idle_when
        if not idle or name in state.written or not state.written:
            self._wake_since.pop(name, None)
            return False
        since = self._wake_since.setdefault(name, inputs.now)
        if (inputs.now - since).total_seconds() < IDLE_WAKE_S:
            return True
        self._wake_since.pop(name, None)
        return False

    def _readback_s(self, state: ExecState, name: str) -> float:
        """How long this write may take to read back: the role's longer wait (`Role.readback_s`) only for a write
        that starts or changes a command. A restore and a peak cover keep the ledger's own, so one the link dropped
        is sent again soon (both are idempotent, and the house stands on the grid without the battery meanwhile)."""
        wait = self.control.role(name).readback_s
        if wait is None or state.phase == "restoring" or self._covering(state, name):
            return READBACK_DEADLINE_S
        return wait

    def _fuse_hand_back(self) -> bool:
        """A hand-back for the fuse, or one a near fuse hurries: its roles are written at once, each read back
        afterwards."""
        return self.state.phase == "restoring" and _for_fuse(self.state)
