"""The executor's hand-back: what is written back and when it is done (`Role.restored`, the brand's normal state), the
retries of a restore that is not taken, the watch after it (`settle_s`), and the restart that hands a stored
snapshot back first."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from ...core.clock import fixed_offset
from ..commands import NORMAL, BrandControl, Native, reading
from ..ledger import Ledger, same
from ..shadow import MIN_DIVERGENCE_S
from ..plan_model import ACTION_EXPORT_DISCHARGE, ACTION_HOLD
from .const import (
    BATTERY_MAX_AGE_S,
    DAILY_WRITE_CAP,
    FUSE_AWAIT_S,
    FUSE_SEND_GAP_S,
    FUSE_SENDS,
    FUSE_SLOW_S,
    LATE_S,
    LATE_UNREAD_S,
    RATE_TOLERANCE_KW,
    RESTORE_ATTEMPTS,
    RESTORE_HEADROOM_A,
    RESTORE_PACED_S,
    RESTORE_READ_WAIT_S,
    RESTORE_RETRY_S,
    SETTLE_ATTEMPTS,
    _FUSE_REASONS,
)
from .fuse import _import_headroom_a
from .helpers import _blocking, _event, _for_fuse, _idle, _owed, _without
from .state import ExecInputs, ExecState, LateRow
from .values import _tolerance

_LOGGER = logging.getLogger(__package__)


class HandBack:
    """The hand-back and the restore's retries. A mixin of `Executor`, on its state, control, ledger and monitor."""

    # `Executor`'s own, which this mixin works on.
    state: ExecState
    control: BrandControl
    ledger: Ledger
    _fuse_blind: bool
    answers_lost: tuple[str, ...]
    command_left_told: bool
    own_command_told: bool
    _daily_cap: int
    _next_role: Callable[[ExecState, ExecInputs], str | None]

    def restart(self, now: datetime) -> list[dict[str, Any]]:
        """After a restart: a stored snapshot is restored before anything else. A write that may still land has its
        time counted again: it may have landed while Home Assistant was down."""
        now = fixed_offset(now)
        if self.state.late:
            until = now + timedelta(seconds=LATE_S)
            self.state = replace(
                self.state, late={name: replace(row, since=now, until=until) for name, row in self.state.late.items()}
            )
        state = self.state
        if not state.holds_snapshot:
            if state.phase in ("active", "restoring"):
                self.state = replace(state, phase="idle", pending=None)
            return []
        # A write in flight when HA stopped is no longer awaited: the restore reads every role afresh. A stored
        # `retake` counts only for a control that has a silence to undo (storage is untrusted).
        self.state = replace(
            state, pending=None, in_flight=(), retries={}, unrestored=(), retake=state.retake and self._can_retake()
        )
        self.answers_lost = self._answers_lost(state)
        return self._begin_restore(now, "restart")

    def _answers_lost(self, state: ExecState) -> tuple[str, ...]:
        """The roles SpotNav wrote that are read by the device's answer to each request (`Role.answer`, Ferroamp's
        last request): after a restart their sensor shows what Home Assistant last saved of it, without the answer,
        and that may be older than SpotNav's request (the saved states are a quarter of an hour old after a power
        cut) or nothing at all. The hand-back ends such a role with a request of its own that the device answers,
        whatever the sensor shows (`Writer._answer_owed`)."""
        lost: list[str] = []
        for name in state.written:
            try:
                role = self.control.role(name)
            except KeyError:
                continue  # a stored role this version no longer has
            if role.answer is not None:
                lost.append(name)
        return tuple(lost)

    def reset(self) -> None:
        """Lift a block (the part's next explicit decision); never while a snapshot waits to be restored."""
        if self.state.phase == "blocked" and not self.state.holds_snapshot:
            # A restore not held gets its attempts again (the record stays: the next look writes it again).
            self.state = replace(self.state, phase="idle", blocked=None, reason=None, given_up=(), settle_misses=0)

    def _not_taken(self, now: datetime, role: str, why: str, **detail: Any) -> list[dict[str, Any]]:
        events = [_event(now, "not_taken", role, why=why, **detail)]
        state = self.state
        if state.phase == "restoring":
            misses = state.restore_misses.get(role, (0, now))[0] + 1
            self.state = state = replace(state, restore_misses=state.restore_misses | {role: (misses, now)})
            attempts = state.retries.get(role, (0, now))[0] + 1
            # One whose misses have reached the day's writes is given up at once, and tried again once an hour
            # (`restore_paced`); never in a hand-back written for the fuse, which has its own bound (`_send_due`).
            if attempts > RESTORE_ATTEMPTS or (self._restore_spent(role) and not _for_fuse(state)):
                # Every retry spent: the role is left; its snapshot stays and is tried again after a restart.
                retries = {name: row for name, row in state.retries.items() if name != role}
                self.state = replace(state, retries=retries, unrestored=(*state.unrestored, role))
                events.append(_event(now, "restore_failed", role))
            else:
                at = now + timedelta(seconds=RESTORE_RETRY_S[attempts - 1])
                self.state = replace(state, retries=state.retries | {role: (attempts, at)})
        elif state.phase == "active":
            # A call given up on is its own reason: its block clears by itself (`CALL_TIMEOUT_BLOCK_S`) and a
            # verification counts it as the moment's (`gate.FAILING_ABORTS` does not name it).
            reason = f"call_timeout:{role}" if why == "call_timeout" else f"write_not_taken:{role}:{why}"
            events += self._begin_restore(now, reason)
        return events

    def _begin_restore(self, now: datetime, reason: str) -> list[dict[str, Any]]:
        state = self.state
        if state.phase == "restoring" or (state.phase != "active" and not state.holds_snapshot):
            return []
        self.monitor.stop(now)
        if state.altered is not None and reason in _FUSE_REASONS:
            # SpotNav's own command with a value set from outside, near the fuse: SpotNav ends its own command (the
            # limits stay the other writer's).
            state = replace(state, given_up=_without(state.given_up, state.altered))
            entity_id = state.entities.get(state.altered)
            if entity_id is not None:
                self.ledger.release(entity_id)
        if state.retake and (not self._can_retake() or reason.startswith("management_changed:")):
            # Someone else drives the battery in SpotNav's own silence (EcoFlow's app forcing a charge, read as the
            # inverter following a setpoint past the integration's `handing_back`): the silence is not undone, since
            # turning Modbus Control on again would take the battery from them; the plain hand-back writes the rest.
            state = replace(state, retake=False)
        target = self._retake_target(state) if state.retake else self._restore_target(state)
        command = self.control.command_role
        if state.phase == "active" and command is not None and command in state.target:
            # The command as the action last wanted it stays SpotNav's own through the hand-back, whose own values
            # replace the target below: a limit written alone just before (the charge lowered for the fuse, one role
            # a look) makes the command read that value only now, and it must never be taken for another system's
            # (`Claims._foreign`). One begun from anything but a running action (a restore tried again) keeps the
            # one it had.
            state = replace(state, handed_command={command: state.target[command]})
        blocked = reason if _blocking(reason) else state.blocked
        fuse = reason in _FUSE_REASONS
        if fuse:
            state = self._await_own(state, target)
        # A restore given up and tried again is the same hand-back: what a near fuse already sent again for it counts
        # on (`_hurry`). A hand-back begun for the fuse has its first write counted.
        again = state.phase == "blocked" and (state.blocked or "").startswith(("restore_failed", "restore_not_held"))
        self.state = replace(
            state, phase="restoring", target=target, reason=reason, blocked=blocked, sent=(), renew=(),
            retries={}, unrestored=(), management_unknown_since=None, silent_since=None, covered_at=None, peak_low_since=None,
            charging_since=None, discharging_since=None, over_since=None, priming=False, confirmed=(), phase_bad=(), house_kw=None,
            fuse_near=False, fuse_sends=state.fuse_sends if again else int(fuse),
            fuse_sent_at=state.fuse_sent_at if again else (now if fuse else None),
        )
        self._release_unset()
        # A new hand-back waits for its own first readings (`_restore_unread`), never on an earlier one's wait.
        self.restore_wait_since = {}
        self.own_command_told = False
        self._surplus_raised_at = None
        return [_event(now, "hand_back", reason)]

    def follow_rename(self, old: str, new: str) -> bool:
        """An entity SpotNav holds, or watches after a hand-back, was renamed (the shell knows it by its unique id,
        `control/follow.py`): everything kept under the old id goes on under the new one, so the hand-back writes the
        entity that is there. Whether anything was kept under it."""
        state = self.state
        entities = {name: new if entity_id == old else entity_id for name, entity_id in state.entities.items()}
        late = {name: replace(row, entity_id=new) if row.entity_id == old else row for name, row in state.late.items()}
        settle = {
            name: (row[0], row[1], row[2], new) if row[3] == old else row for name, row in state.settle.items()
        }
        if (entities, late, settle) == (state.entities, state.late, state.settle):
            return False
        self.state = replace(state, entities=entities, late=late, settle=settle)
        self.ledger.rename(old, new)
        return True

    def held_entities(self) -> tuple[str, ...]:
        """Every entity id the state keeps something under: held, watched for a late write or for a restore."""
        state = self.state
        return tuple(dict.fromkeys((
            *state.entities.values(), *(row.entity_id for row in state.late.values()),
            *(row[3] for row in state.settle.values() if row[3]),
        )))

    def _restore_spent(self, name: str) -> bool:
        """Whether the restore writes of `name` that the plant did not take have reached the day's writes for a
        setting (`ExecState.restore_misses`)."""
        return self.state.restore_misses.get(name, (0, None))[0] >= self._daily_cap

    def restore_paced(self, now: datetime) -> tuple[str, ...]:
        """The roles given up (`ExecState.unrestored`) that are not tried again yet: spent (`_restore_spent`) and
        last found not taken less than `RESTORE_PACED_S` ago. A clock that stepped back does not hold one."""
        state = self.state
        return tuple(
            name for name in state.unrestored
            if self._restore_spent(name)
            and 0.0 <= (now - state.restore_misses[name][1]).total_seconds() < RESTORE_PACED_S
        )

    def _await_own(self, state: ExecState, target: Mapping[str, Native]) -> ExecState:
        """For a hand-back for the fuse: no write still awaited holds the rest back. One awaited with the value the
        hand-back itself would write (the peak cover's lift) is read back while the rest is written. One awaited with
        any other value (the action's own write, a renewal, not shown yet) is no longer waited for: the hand-back
        writes over it in its own order, so the write that stops a charge goes out first and never waits for the
        charge's own write to show. That older write may still land: it stays in `ExecState.unshown` and is watched
        after the hand-back (`_await_late`)."""
        awaited = tuple(dict.fromkeys(name for name in (*state.in_flight, state.pending) if name is not None))
        own: list[str] = []
        for name in awaited:
            entity_id = state.entities.get(name)
            claim = None if entity_id is None else self.ledger.claim(entity_id)
            if claim is not None and claim.owned is None and name in target and claim.intended == target[name]:
                own.append(name)
            elif claim is not None and claim.owned is None and entity_id is not None:
                # No longer awaited, so its claim ends too: were it to read back later (while the role's restore
                # waits its turn) it would count as a write of this hand-back read back.
                self.ledger.release(entity_id)
        return replace(state, pending=None, in_flight=tuple(own))

    def _near_fuse(self, inputs: ExecInputs) -> bool:
        """Whether a hand-back that is not done stands under a near fuse: one running, or one whose restore was given
        up and waits to be tried again, whatever action it hands back (one the fuse does not hand back while it runs,
        covering the house, may have followed a charge whose stop never took, and the stored state after a restart
        does not tell), one of a write that landed late or a restore that did not hold, and one blocked with a
        restore the plant did not keep (`_left_standing`). The stop it owes may
        not have been taken, so a command may still run. Judged on the headroom its action is handed back on while
        it runs (a sale's: the phases that import). Never without the site's measurement or with the headroom
        unknown, off the grid, or for the export limit (its hand-back adds no import)."""
        state = self.state
        unfinished = state.phase == "restoring" or self._left_standing(state)
        if not unfinished or self.control.kind == "export" or not inputs.measurement_ok or inputs.facts.on_grid is False:
            return False
        ran = state.leaving or state.action
        headroom = _import_headroom_a(inputs) if ran == ACTION_EXPORT_DISCHARGE else inputs.headroom_a
        return headroom is not None and headroom < RESTORE_HEADROOM_A

    @staticmethod
    def _left_standing(state: ExecState) -> bool:
        """Whether the control is blocked with a value of SpotNav's that may still stand at the plant: a restore
        given up (its snapshot kept), or one the plant did not keep (`restore_not_held`, still watched)."""
        if state.phase != "blocked":
            return False
        blocked = state.blocked or ""
        if blocked.startswith("restore_failed"):
            return state.holds_snapshot
        return blocked.startswith("restore_not_held") and bool(state.settle) and not state.holds_snapshot

    def _still_runs(self, inputs: ExecInputs) -> bool:
        """Whether the battery's own power shows that the command handed back may still run: it charges (or, for a
        sale, discharges) by more than the rate's tolerance; for a hold, it does not discharge by more than that (a
        hold that stands shows as a battery that does not cover the house); or its power is not known or stale."""
        power, age = inputs.facts.power_kw, inputs.battery_age_s
        if power is None or age is None or age > BATTERY_MAX_AGE_S:
            return True
        ran = self.state.leaving or self.state.action
        if ran == ACTION_EXPORT_DISCHARGE:
            return power < -RATE_TOLERANCE_KW
        if ran == ACTION_HOLD:
            return power > -RATE_TOLERANCE_KW
        return power > RATE_TOLERANCE_KW

    def _send_due(self, now: datetime) -> bool:
        """Whether this hand-back may send its lost writes again for the fuse now: the first `FUSE_SENDS` no closer
        than `FUSE_SEND_GAP_S`, then no closer than `FUSE_SLOW_S` up to the recipe's own writes a day, and for a slow
        recipe none after the first (see `FUSE_SENDS`). A clock that stepped back does not hold it."""
        state = self.state
        fast = state.fuse_sends < FUSE_SENDS
        most = max(FUSE_SENDS, min(DAILY_WRITE_CAP, self.control.write_cap("setting")))
        if not fast and (self.control.slow or state.fuse_sends >= most):
            return False
        gap = FUSE_SEND_GAP_S if fast else FUSE_SLOW_S
        return state.fuse_sent_at is None or not 0.0 <= (now - state.fuse_sent_at).total_seconds() < gap

    def _lost(self, state: ExecState, inputs: ExecInputs) -> tuple[str, ...]:
        """The running hand-back's writes that count as lost near the fuse: a restore given up, one waiting for its
        retry (its call failed, or its read-back time ran out), and one awaited whose call failed in the last look
        (`ExecInputs.failed`, where the look has not been told yet) or that has not shown for `FUSE_AWAIT_S`. Not one
        awaited whose role is idle as its switch is off (`Role.idle_when`: it never reads back, and the plant is out
        of the command): it ends by its own read-back time as before."""
        now = inputs.now
        awaited = tuple(name for name in (state.pending, *state.in_flight) if name is not None)
        lost = [*state.unrestored]
        lost += [name for name, (_count, at) in state.retries.items() if name not in awaited and now < at]
        for name in awaited:
            entity_id = state.entities.get(name)
            claim = None if entity_id is None else self.ledger.claim(entity_id)
            wanted = state.target.get(name)
            if name in inputs.failed:
                lost.append(name)
            elif (
                claim is not None and wanted is not None and claim.intended == wanted
                and (now - claim.at).total_seconds() >= FUSE_AWAIT_S
                and not _idle(self.control.role(name), inputs.reads.get(name))
            ):
                lost.append(name)
        return tuple(dict.fromkeys(lost))

    def fuse_may_send(self, now: datetime) -> bool:
        """For the fuse watch, before it reads anything of the site: whether a near fuse could make a look now write
        something (`fuse_send_due`, which needs the look's inputs, says whether it would). Only the state, the
        count and the gap are read."""
        state = self.state
        if self.control.kind == "export":
            return False
        if state.phase == "restoring":
            return not _for_fuse(state) or self._send_due(now)
        return self._left_standing(state) and self._send_due(now)

    def fuse_send_due(self, inputs: ExecInputs) -> bool:
        """For the fuse watch (`control/fuse_watch.py`): whether a look now would write something a look without the
        near fuse would not: a hand-back not yet written as one for the fuse, or one with a lost write to send again
        (`_hurry`)."""
        if not self._near_fuse(inputs):
            return False
        state = self.state
        if state.phase == "blocked":
            return self._send_due(inputs.now)
        return not _for_fuse(state) or (
            self._send_due(inputs.now) and bool(self._lost(state, inputs))
        )

    def _hurry(self, inputs: ExecInputs) -> tuple[bool, list[dict[str, Any]]]:
        """A near fuse against a hand-back that is not done (`_near_fuse`): the write that stops the command must not
        wait. The hand-back is written from now on as one begun for the fuse: every role at once in the hand-back's
        order (the stop first), over a write of the action still awaited. The wait for a first reading after a
        restart is ended too, but only in a look in which the fuse is near and the battery's own power shows that the
        command may still run (`_still_runs`): a value found unread may be another system's, and is written over
        blind only on that evidence. What it has lost (`_lost`) is sent again now instead of after the restore's own retry (30 s
        to 10 minutes, then every 15), and a restore given up is tried again now. How often is bounded (`_send_due`:
        six times, then about once a minute up to the recipe's writes a day); after that the restore's own retries go
        on, and what the fuse sent again is not counted among their attempts. Whether something lost is sent again in this
        look (counted in `step` once it is written), and the events."""
        if not self._near_fuse(inputs):
            return False, []
        now = inputs.now
        due = self._send_due(now)
        events: list[dict[str, Any]] = []
        if self.state.phase == "blocked":
            if not due:
                return False, []
            if (self.state.blocked or "").startswith("restore_not_held"):
                # A restore the plant did not keep, given up after `SETTLE_ATTEMPTS`: SpotNav's value may stand, so
                # it is written again, within the fuse's own bound, and watched again after (`_settle`).
                state = self.state
                named = (state.blocked or "").partition(":")[2].split(",")
                rows = {name: row for name, row in state.settle.items() if name in named}
                if not rows:
                    return False, []
                self.state = replace(
                    state, action=None, leaving=None, snapshot={name: row[0] for name, row in rows.items()},
                    restore_values={name: row[1] for name, row in rows.items()},
                    entities={name: row[3] for name, row in rows.items()},
                    wrote={name: row[2] for name, row in rows.items()}, written=tuple(rows),
                    settle={name: row for name, row in state.settle.items() if name not in rows}, settle_until=None,
                    released_at=now,
                )
                events = self._begin_restore(now, "restore_not_held")
            else:
                events = self._begin_restore(now, "restore_again")
        state = self.state
        if state.phase != "restoring":
            return False, events
        self._fuse_blind = self._still_runs(inputs)
        state = self._await_own(replace(state, fuse_near=True), state.target)
        lost = self._lost(state, inputs) if due else ()
        if lost:
            state = replace(
                state, in_flight=tuple(name for name in state.in_flight if name not in lost), retries={}, unrestored=(),
            )
        self.state = state
        return bool(lost or events), events

    def _unload_at_once(self, inputs: ExecInputs) -> None:
        """Home Assistant stops or the site's entry unloads (`ExecInputs.stopping` "unload") while a write for the
        action has not read back (`ExecState.unshown`): nothing looks after the unload, and its hand-back has half a
        minute, less than a read-back may take. So that hand-back is written as one a near fuse hurries
        (`ExecState.fuse_near`, `_for_fuse`): every role at once in the hand-back's order, the stop first, over the
        write still awaited and whatever such a role reads (`_owed`), while a write that raises the power waits for
        the stop to read back (`Ordering._raise_waits`). What it wrote over may still land, and is watched
        (`_await_late`; a restart counts its time again). An unload with every write read back, and any other stop
        (control turned off: the looks go on), is handed back one write a look as before."""
        state = self.state
        if inputs.stopping != "unload" or state.phase != "restoring" or _for_fuse(state) or not state.unshown:
            return
        self.state = self._await_own(replace(state, fuse_near=True), state.target)

    def _unload_idle_done(self, inputs: ExecInputs) -> None:
        """In a hand-back begun by an unload and written at once (`_unload_at_once`): a role still awaited that reads
        idle as its switch is off (`Role.idle_when`, Sigenergy's mode select) is no longer waited for once it is the
        only thing left, so every other role has read back, the switch among them. It can never read back, the plant
        is out of the command the role belongs to, and the unload has half a minute. It is not counted as read back:
        `_finish` keeps it as unsure (`ExecState.unsure`), so the next start writes the recipe's safe values before
        the switch, as after a fuse hand-back. With the switch not read back (a plant that answers nothing) it waits
        as before."""
        state = self.state
        if state.phase != "restoring" or state.reason != "unload" or not state.fuse_near or not state.in_flight:
            return
        if state.pending is not None or state.retries or state.unrestored:
            return
        if not all(_idle(self.control.role(name), inputs.reads.get(name)) for name in state.in_flight):
            return
        rest = replace(state, in_flight=())
        if self._next_role(rest, inputs) is not None:
            return
        for name in state.in_flight:
            entity_id = state.entities.get(name)
            if entity_id is not None:
                self.ledger.release(entity_id)
        self.state = rest

    def _restore_target(self, state: ExecState) -> dict[str, Native]:
        """What a hand-back writes: each role's value as found, or the brand's normal one for a role without one."""
        target: dict[str, Native] = {}
        normal = NORMAL.get(self.control.brand, {})
        for role in self.control.roles:
            if role.name in state.given_up:
                continue
            if role.restored and role.name in state.restore_values:
                target[role.name] = state.restore_values[role.name]
            elif role.name in normal and role.name in state.entities:
                target[role.name] = normal[role.name]
        return target

    def _settle_retries(self, inputs: ExecInputs) -> None:
        """Drop the retry of a restore write that is no longer needed: the role now reads what the hand-back wants
        (Sigenergy's mode select goes unavailable once Remote EMS is off, before its own write reads back), or it
        is no longer the hand-back's to write. Its claim, if any, is released. Without this the hand-back would wait
        for a retry `_next_role` never makes."""
        state = self.state
        if state.phase != "restoring" or not state.retries:
            return
        retries = dict(state.retries)
        for name in list(retries):
            if name == state.pending or name in state.in_flight:
                continue
            wanted = state.target.get(name)
            role, read = self.control.role(name), inputs.reads.get(name)
            if wanted is not None and name not in state.given_up and (
                _owed(state, role, read) or not self._satisfied(role, wanted, read, restoring=True)
            ):
                continue
            del retries[name]
            entity_id = state.entities.get(name)
            if entity_id is not None:
                self.ledger.release(entity_id)
        if retries != state.retries:
            self.state = replace(state, retries=retries)

    def _finish(self, inputs: ExecInputs) -> list[dict[str, Any]]:
        """A restore with nothing left to write ends: claims released, the snapshot dropped (kept for a role whose
        restore was given up)."""
        state = self.state
        if state.phase != "restoring" or state.pending is not None or state.in_flight or state.retries:
            return []
        if self._next_role(state, inputs) is not None:
            return []
        now = inputs.now
        if state.retake:
            # Taken back after a silence: now the hand-back proper.
            self.state = replace(state, retake=False, target=self._restore_target(state), sent=(), confirmed=())
            return [_event(now, "retaken", state.reason or "")]
        for name, entity_id in state.entities.items():
            if name not in state.unrestored:
                self.ledger.release(entity_id)
        waiting = tuple(
            role.name for role in self.control.roles
            if role.method == "button" and role.name in state.target and role.name not in state.sent
            and role.name not in state.given_up and role.name not in state.unrestored
        )
        if state.unrestored and waiting:
            # A button that waited for a role whose restore was given up was never pressed: not handed back either
            # (kept with every role of the hand-back, and pressed once they read as handed back).
            state = replace(state, unrestored=(*state.unrestored, *waiting))
        state = self._await_late(state, now)
        if state.unrestored and (state.blocked or "").startswith("restore_not_held"):
            # A restore the plant did not keep, written again for the fuse (`_hurry`) and not taken now either: back
            # to its block and its watch as they were, never a restore tried again every quarter of an hour.
            rows = {
                name: (state.snapshot[name], state.restore_values[name], state.wrote[name], state.entities[name])
                for name in state.entities
                if name in state.snapshot and name in state.restore_values and name in state.wrote
            }
            self.state = replace(
                state, phase="blocked", target={}, snapshot={}, restore_values={}, entities={}, device_id=None,
                snapshot_at=None, written=(), sent=(), renew=(), unrestored=(), confirmed=(), released_at=now,
                settle=state.settle | rows, settle_until=None, phase_kw=None, leaving=None, handed_command={},
            )
            return [_event(now, "restore_failed", ",".join(state.unrestored))]
        if state.unrestored:
            kept = set(state.unrestored)
            if any(role.method == "button" and role.name in kept for role in self.control.roles):
                # A press given up sends, when it is tried again, whatever the integration holds by then: every role
                # of the hand-back is kept, so each is read first and written again where it no longer reads as
                # handed back (SolaX's remote control must read Disabled before the trigger is pressed).
                kept = set(state.entities)
            # One given up to someone else that a raise waits for is kept too, so the next try still knows what it
            # must read before the raise is made (`Ordering._raise_waits`).
            kept |= set(state.given_up) & set(state.entities)
            self.state = replace(
                state, phase="blocked", blocked=f"restore_failed:{','.join(state.unrestored)}", target={},
                snapshot={k: v for k, v in state.snapshot.items() if k in kept},
                restore_values={k: v for k, v in state.restore_values.items() if k in kept},
                entities={k: v for k, v in state.entities.items() if k in kept},
                written=tuple(name for name in state.written if name in kept),
                sent=(), renew=(), released_at=now, phase_kw=None, leaving=None,
                restore_misses={name: row for name, row in state.restore_misses.items() if name in kept},
            )
            return [_event(now, "restore_failed", ",".join(state.unrestored))]
        self.answers_lost = ()
        blocked = state.blocked
        if blocked is not None and blocked.startswith("restore_failed"):
            blocked = None
        if state.reason == "daily_write_cap":
            blocked = "daily_write_cap"
        # Kept through a late write's hand-back (`_late`); none is left at any other.
        settle = dict(state.settle)
        if self.control.settle_s > 0:
            # Watched a while: a restore that only Home Assistant echoed may show SpotNav's value again.
            settle |= {
                name: (state.snapshot[name], state.restore_values[name], state.wrote[name], state.entities[name])
                for name in state.written
                if name in state.snapshot and name in state.restore_values and name in state.wrote
                and name in state.entities and name not in state.given_up
            }
        # A role that goes idle with the switch, written by the action, and handed back without a read-back.
        unsure = tuple(
            role.name for role in self.control.roles
            if role.idle_when and role.name in state.written and role.name in state.target
            and role.name not in state.confirmed
        )
        self._tell_command_left(state)
        self.state = replace(
            state, phase="blocked" if blocked else "idle", blocked=blocked, action=None, rate_kw=0.0, target={},
            # The command seen altered was this action's: kept with a block (as `given_up` is), else the next
            # action starts with none (issue 44).
            handed_command={}, altered=state.altered if blocked else None,
            snapshot={}, restore_values={}, entities={}, device_id=None, snapshot_at=None, sent=(), renew=(),
            released_at=now, given_up=state.given_up if blocked else (), written=(), confirmed=(),
            unsure=tuple(dict.fromkeys((*state.unsure, *unsure))), phase_kw=None, wrote={},
            settle=settle, settle_until=now + timedelta(seconds=self.control.settle_s) if settle else None,
            settle_misses=state.settle_misses if settle else 0, leaving=None,
            # Every role is handed back: the plant takes its writes again, and no count is kept against it.
            restore_misses={},
        )
        # Whether this hand-back shows the plant restored (`gate.plan_proved`'s `normal`): something was written, every
        # role was written back or read as found (`_next_role` left none, none was given up to another writer or
        # could not be restored), nothing blocks, no restore is still watched for holding (`settle`) and no write may
        # still land (`late`).
        clean = bool(state.written) and not blocked and not state.given_up and not settle and not state.late
        return [_event(now, "handed_back", state.reason or "", written=list(state.written), clean=clean)]

    def _tell_command_left(self, state: ExecState) -> None:
        """A hand-back that ends with the role that holds the whole command given up (`BrandControl.command_role`):
        the command was read as another system's and left as it stood, with the limits that act in it, so it may
        still run (until its own expiry, where it has one) with nothing of SpotNav's watching it. The state kept
        afterwards no longer says so (`given_up` is cleared with a hand-back that does not block), so it is said in
        the log: once, and again only after a hand-back that left nothing, never at every hand-back of a plant
        another system commands all day."""
        name = self.control.command_role
        if name is None or name not in state.given_up:
            self.command_left_told = False
            return
        if state.blocked is not None or (state.reason or "").startswith("altered_ended"):
            # A block keeps the roles given up and names why (a change made outside while the action ran): said
            # already, and nothing is hidden. A command that was seen ended by the device's own expiry
            # (`altered_ended`) no longer runs.
            return
        if self.command_left_told:
            return
        self.command_left_told = True
        _LOGGER.warning(
            "SpotNav battery control: the hand-back (%s) left the %s of the home battery (%s) as it stood: it read as"
            " another system's command, so SpotNav wrote nothing to it. If nothing else controls the battery, the"
            " command may still run until it ends by itself; please report this with a debug bundle",
            state.reason, name.replace("_", " "), state.entities.get(name),
        )

    def _await_late(self, state: ExecState, now: datetime) -> ExecState:
        """At a hand-back's end: the roles whose write for an action never read back are watched for `LATE_S`
        (`ExecState.late`), beside those still watched from before. One given up is someone else's; one whose
        restore failed keeps its snapshot, and is watched once that restore is done."""
        until = now + timedelta(seconds=LATE_S)
        rows: dict[str, LateRow] = {}
        left: list[str] = []
        for name in state.unshown:
            if name in state.unrestored:
                left.append(name)
                continue
            restore, wrote, entity_id = state.target.get(name), state.wrote.get(name), state.entities.get(name)
            if restore is None or wrote is None or entity_id is None or name in state.given_up or restore == wrote:
                continue
            rows[name] = LateRow(state.snapshot.get(name, ""), restore, wrote, entity_id, now, until)
        return replace(state, unshown=tuple(left), late=state.late | rows)

    def _late(self, inputs: ExecInputs) -> list[dict[str, Any]]:
        """After a hand-back (`ExecState.late`): a role that reads the value SpotNav wrote and never saw read back, in
        the time it may (`LateRow.until`), took it after all (a slow link, a call given up on). It is handed back,
        once, before anything new is taken over (and with control off: `BatteryControl._async_release`), so it never
        becomes the value found. While an action or a hand-back runs it is only noted (`LateRow.seen`), and handed
        back once that ends. After its time the same value is someone's choice. A block for a change made outside
        stands: which of the two it was cannot be told.

        Any other value than the one handed back is someone else's once it lasts `MIN_DIVERGENCE_S` (one reading may be
        a glitch). A role that cannot be read has its time counted again, for `LATE_UNREAD_S` at most (one idle as its
        switch is off counts as read, another entity than the one written as neither); one that landed and then cannot
        be read, in any of these ways, is kept for `LATE_UNREAD_S` on end. One whose restore is watched itself
        (`settle`) is left to that."""
        state = self.state
        if not state.late:
            return []
        now = inputs.now
        free = state.phase in ("idle", "blocked") and not state.holds_snapshot
        keep: dict[str, LateRow] = {}
        landed: dict[str, LateRow] = {}
        for name, row in state.late.items():
            over = now >= row.until and not row.seen
            # One that landed has no such time, but is not kept for good where it cannot be read.
            unread_since = row.unread_since or now
            gone = (now - unread_since).total_seconds() >= LATE_UNREAD_S if row.seen else over
            away = replace(row, unread_since=unread_since) if row.seen else row
            try:
                role = self.control.role(name)
            except KeyError:
                role = None  # another variant's role (`use_variant`): not read while this one runs
            read = inputs.reads.get(name)
            if role is None or (read is not None and read.entity_id is not None and read.entity_id != row.entity_id):
                if not gone:
                    keep[name] = away
                continue
            shown = None if read is None else read.state
            now_read = reading(role, shown)
            step = None if read is None else _tolerance(role, read)
            if now_read is None:
                unread = not (role.idle_when and shown in role.idle_when)
                again = unread and not row.seen and (now - row.since).total_seconds() < LATE_UNREAD_S
                if again and (row.until - now).total_seconds() < LATE_S / 2:
                    # Not at every look: each change is stored.
                    keep[name] = replace(row, until=now + timedelta(seconds=LATE_S))
                elif again or not gone:
                    keep[name] = away
                continue
            if row.unread_since is not None:
                row = replace(row, unread_since=None)
            if over:
                continue
            if name in state.settle:
                keep[name] = row
            elif same(row.wrote, now_read, step):
                if free:
                    landed[name] = row
                else:
                    # Not one this action wrote itself: that is its own until it ends.
                    keep[name] = row if row.seen or name in state.written else replace(row, seen=True, other_since=None)
            elif same(row.restore, now_read, step):
                if not (row.seen and free):  # seen, and set back since: over
                    keep[name] = replace(row, other_since=None) if row.other_since is not None else row
            elif not free and name in state.written:
                keep[name] = row  # this action's own value
            elif row.other_since is None:
                keep[name] = replace(row, other_since=now)
            elif (now - row.other_since).total_seconds() < MIN_DIVERGENCE_S:
                keep[name] = row
        if not landed:
            if keep != state.late:
                self.state = replace(state, late=keep)
            return []
        device_id = next(
            (read.device_id for name in landed if (read := inputs.reads.get(name)) is not None and read.device_id), None
        )
        self.state = replace(
            state, action=None, leaving=None, snapshot={name: row.found for name, row in landed.items()},
            restore_values={name: row.restore for name, row in landed.items()},
            entities={name: row.entity_id for name, row in landed.items()}, device_id=device_id,
            wrote={name: row.wrote for name, row in landed.items()}, written=tuple(landed), unshown=(),
            settle={name: row for name, row in state.settle.items() if name not in landed}, late=keep, released_at=now,
            # Landing during a later action it read as someone else's change, and the role was given up.
            given_up=tuple(name for name in state.given_up if name not in landed),
        )
        return [_event(now, "late_write", ",".join(landed))] + self._begin_restore(now, "late_write")

    def _settle(self, inputs: ExecInputs) -> list[dict[str, Any]]:
        """After a hand-back (`ExecState.settle`): a role that reads SpotNav's value again did not keep its restore
        (a cloud refused it, or only Home Assistant echoed it). It is written again, `SETTLE_ATTEMPTS` times; then the
        control blocks (`restore_not_held:<roles>`, the value found is kept so the facts still read it) until the role
        reads the value found or someone else's. A role that reads someone else's value is no longer watched; the
        watch ends `settle_s` after the hand-back."""
        state = self.state
        now = inputs.now
        if not state.settle or state.phase not in ("idle", "blocked") or state.holds_snapshot:
            return []
        keep: dict[str, tuple[str, Native, Native, str]] = {}
        not_held: list[str] = []
        for name, row in state.settle.items():
            _found, restore, wrote, _entity = row
            try:
                role = self.control.role(name)
            except KeyError:
                continue
            read = inputs.reads.get(name)
            now_read = reading(role, None if read is None else read.state)
            step = None if read is None else _tolerance(role, read)
            if now_read is None or same(restore, now_read, step):
                keep[name] = row
            elif same(wrote, now_read, step):
                keep[name] = row
                not_held.append(name)
        stuck = state.phase == "blocked" and (state.blocked or "").startswith("restore_not_held")
        if not not_held:
            if stuck:
                # Set back (by hand) or taken by someone else: nothing of SpotNav's is left standing.
                self.state = replace(state, phase="idle", blocked=None, reason=None, settle={}, settle_until=None,
                                     settle_misses=0)
                return [_event(now, "unblocked", state.blocked or "")]
            if not keep or state.settle_until is None or now >= state.settle_until:
                self.state = replace(state, settle={}, settle_until=None, settle_misses=0)
            elif keep != state.settle:
                self.state = replace(state, settle=keep)
            return []
        if stuck:
            if keep != state.settle:
                self.state = replace(state, settle=keep)
            return []
        misses = state.settle_misses + 1
        events = [_event(now, "restore_not_held", ",".join(not_held), attempt=misses)]
        if misses > SETTLE_ATTEMPTS:
            self.state = replace(
                state, phase="blocked", blocked=f"restore_not_held:{','.join(not_held)}", settle=keep,
                settle_until=None, settle_misses=misses,
            )
            return events
        rows = {name: keep[name] for name in not_held}
        self.state = replace(
            state, action=None, leaving=None, snapshot={name: row[0] for name, row in rows.items()},
            restore_values={name: row[1] for name, row in rows.items()},
            entities={name: row[3] for name, row in rows.items()},
            wrote={name: row[2] for name, row in rows.items()}, written=tuple(not_held),
            settle={}, settle_until=None, settle_misses=misses, released_at=now,
        )
        return events + self._begin_restore(now, "restore_not_held")

    def _release_unset(self) -> None:
        """A role the running action no longer sets (and no hand-back writes) is the plant's again: its claim is
        released, also for a write still awaited, so the plant's own writes to it are never read as someone else's
        change and nothing waits for its read-back. A brand whose roles are set in every action and handed back
        (every one but a recipe with unparked targets per phase) has no such role."""
        state = self.state
        for name, entity_id in state.entities.items():
            if name in state.target or name in state.given_up:
                continue
            if self.ledger.claim(entity_id) is not None:
                self.ledger.release(entity_id)
            if state.pending == name or name in state.in_flight:
                self.state = state = replace(
                    state, pending=None if state.pending == name else state.pending,
                    in_flight=_without(state.in_flight, name),
                )

    def _normal_value(self, name: str) -> Native | None:
        """What a hand-back writes to a role: its snapshot, or the brand's normal value for one without."""
        role = self.control.role(name)
        if role.restored and name in self.state.restore_values:
            return self.state.restore_values[name]
        if name in self.state.entities:
            return NORMAL.get(self.control.brand, {}).get(name)
        return None

    def _restores_own_only(self, state: ExecState, name: str) -> bool:
        """Whether a hand-back of `name` is checked against SpotNav's own values (`BrandControl.restore_own_only`): a
        role SpotNav wrote, restored now."""
        return self.control.restore_own_only and state.phase == "restoring" and name in state.written

    def _restore_unread(self, state: ExecState, inputs: ExecInputs, name: str) -> bool:
        """Whether the hand-back waits for a first reading of `name` before writing it back
        (`BrandControl.restore_own_only`): after a restart the integration may not have read the inverter yet, and a
        value found then may be someone else's (`_precheck` judges it once it reads). Never for a hand-back begun for
        the fuse; and not in a look in which a near fuse hurries the hand-back while the battery's power shows that
        the command may still run (`_hurry`). At most `RESTORE_READ_WAIT_S`, then written as before."""
        if state.reason in _FUSE_REASONS or self._fuse_blind:
            self.restore_wait_since = {}
            return False
        waits: dict[str, datetime] = {}
        for other in state.target:
            if not self._restores_own_only(state, other):
                continue
            try:
                role = self.control.role(other)
            except KeyError:
                continue  # a stored target's role this version no longer has: nothing to wait for
            read = inputs.reads.get(other)
            if reading(role, None if read is None else read.state) is None:
                waits[other] = self.restore_wait_since.get(other, inputs.now)
        self.restore_wait_since = waits
        since = waits.get(name)
        return since is not None and (inputs.now - since).total_seconds() < RESTORE_READ_WAIT_S
