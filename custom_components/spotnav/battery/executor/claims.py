"""The executor's ownership of what it wrote: each claimed role read against the ledger (confirmed, not read back,
changed by someone else), another system's command on the command role (`command_role`, `mode_limits`), a command
that lapsed by itself, and the read before every write."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..commands import BrandControl, Role, reading
from ..ledger import Ledger, same
from .const import LAPSES_A_DAY, OWN_RECENT_S, RENEW_PRESS_TRIES, _FUSE_REASONS
from .helpers import _event, _without
from .state import ExecInputs, RoleRead
from .values import _tolerance

_LOGGER = logging.getLogger(__package__)

#: How long a hand-back may wait for the command role to read before the person is told, once in the log and on the
#: card's by-hand line (`command_by_hand`): the wait goes on (s).
COMMAND_WAIT_TELL_S = 600.0


class Claims:
    """What SpotNav owns and what is someone else's. A mixin of `Executor`, on its state, control and ledger."""

    if TYPE_CHECKING:
        # `Executor`'s other mixins (`expiry_probe.py`, `handback.py`), seen by the type checker only.
        def _fallback_values(self) -> dict[str, str]: ...

        def _probing(self, inputs: ExecInputs) -> bool: ...

        def _begin_restore(self, now: datetime, reason: str) -> list[dict[str, Any]]: ...

    # `Executor`'s own, which this mixin works on.
    control: BrandControl
    ledger: Ledger
    _fuse_blind: bool
    own_command_told: bool
    _answer_owed: Callable[[Role], bool]

    def _observe_failed_calls(self, inputs: ExecInputs) -> list[dict[str, Any]]:
        """The last look's writes whose service call failed or was given up on: not taken. A button has no read-back
        and is never awaited, so its failed press is known only from here: it is no longer pressed for the target
        (`ExecState.sent`) and counts as any write not taken, so a hand-back presses it again as it retries a restore
        and does not end before a press is taken, and a start is handed back as a call that failed. A renewal's
        press is pressed again at the next looks first (`RENEW_PRESS_TRIES`): the command it renews still runs."""
        now = inputs.now
        events: list[dict[str, Any]] = []
        renewed = self.state.press_out
        if renewed:
            taken = any(name not in inputs.failed for name in renewed)
            self.state = replace(self.state, press_out=(), press_tries=0 if taken else self.state.press_tries)
        for role_name in inputs.failed:
            if self._sent_by(role_name) is not None:
                events += self._kept_call_failed(inputs, role_name)
                continue
            pressed = self._pressed(role_name)
            if pressed and role_name in renewed and self.state.phase == "active":
                tries = self.state.press_tries + 1
                if tries < RENEW_PRESS_TRIES:
                    why = "call_timeout" if role_name in inputs.timed_out else "service_failed"
                    self.state = replace(
                        self.state, press_tries=tries, renew=(*_without(self.state.renew, role_name), role_name),
                    )
                    events.append(_event(now, "not_taken", role_name, why=why, again=tries))
                    continue
                self.state = replace(self.state, press_tries=0)
            if self.state.pending == role_name or role_name in self.state.in_flight or pressed:
                entity_id = self.state.entities.get(role_name)
                if entity_id is not None:
                    self.ledger.release(entity_id)
                self.state = replace(self.state, pending=None if self.state.pending == role_name else self.state.pending,
                                     in_flight=_without(self.state.in_flight, role_name),
                                     sent=_without(self.state.sent, role_name) if pressed else self.state.sent)
                why = "call_timeout" if role_name in inputs.timed_out else "service_failed"
                if why == "service_failed" and self._silent_since(inputs, None):
                    # A call that failed while the plant says nothing at all: no finding about the control.
                    events += self._silent_not_taken(now, role_name, why)
                else:
                    events += self._not_taken(now, role_name, why)
        return events

    def _sent_by(self, name: str) -> str | None:
        """The role whose write sends `name`'s value (`Role.sent_by`), or `None`."""
        try:
            return self.control.role(name).sent_by
        except KeyError:
            return None

    def _kept_call_failed(self, inputs: ExecInputs, name: str) -> list[dict[str, Any]]:
        """A failed call to a role the integration keeps before its own direct write (`Role.sent_by`): no finding.
        The write is still claimed and judged by its read-back (the ledger's `unconfirmed` is the write not taken).
        Where the role that sends it is not running, the integration shows the value kept, so it reads back as any
        write and the sending role is written only after it has: never a send of a value that did not read back.
        Where the sending role already runs for the action (written and read back), the role reads the running
        command's value until that is sent again: it is no longer awaited before the rest, and the sending role is
        sent again at once, as a renewal, carrying the value kept; it reads back from the device then, or not at all
        (and is not taken)."""
        now = inputs.now
        why = "call_timeout" if name in inputs.timed_out else "service_failed"
        events = [_event(now, "call_failed_kept", name, why=why)]
        state = self.state
        sender = self._sent_by(name)
        entity_id = None if sender is None else state.entities.get(sender)
        claim = None if entity_id is None else self.ledger.claim(entity_id)
        if (
            sender is None or state.phase != "active" or state.pending != name or claim is None
            or claim.owned is None or claim.intended != state.target.get(sender) or sender in state.given_up
            or sender in state.renew or sender in state.in_flight
            or (self.control.renewal_cap is not None and state.renewals_today >= self.control.renewal_cap)
        ):
            return events
        self.state = replace(
            state, pending=None, in_flight=(*state.in_flight, name), renew=(*state.renew, sender),
            renewals_today=state.renewals_today + 1,
        )
        events.append(_event(now, "renew", sender))
        return events

    def _pressed(self, name: str) -> bool:
        """Whether `name` is a button pressed for the target now, by a running action or hand-back."""
        if self.state.phase not in ("active", "restoring") or name not in self.state.sent:
            return False
        return any(role.name == name and role.method == "button" for role in self.control.roles)

    def _unanswered_after_restart(self, role: Role, read: RoleRead | None) -> bool:
        """In a hand-back after a restart, a role read by the device's answer whose state no answer since the start
        backs (`commands.answer_seen`): what it shows may be an older request of SpotNav's own, saved before the
        stop, so it is no evidence of anyone else's and the hand-back's own request is sent (`_answer_owed`)."""
        return self.state.phase == "restoring" and self._answer_owed(role) and (read is None or not read.answer_seen)

    def _observe_claims(self, inputs: ExecInputs) -> list[dict[str, Any]]:
        """Each role SpotNav has a claim on, read against it: someone else's command, a command that lapsed, the
        expiry test's fallback, and the ledger's verdict (confirmed, not read back, changed outside)."""
        now = inputs.now
        self._remember_own(now)
        events: list[dict[str, Any]] = self._lease_lapse(inputs, None, None)
        for role in self.control.roles:
            entity_id = self.state.entities.get(role.name)
            claim = None if entity_id is None else self.ledger.claim(entity_id)
            if entity_id is None or claim is None:
                continue
            read = inputs.reads.get(role.name)
            if self._unanswered_after_restart(role, read):
                continue
            now_read = reading(role, None if read is None else read.state)
            expiring = False
            command = role.name == self.control.command_role
            owned = claim.owned if claim.owned is not None else self.renewal_owned.get(role.name)
            lapse = self._lapse_read(inputs, role, read, now_read, claim.intended, owned)
            if lapse:
                # SpotNav's own timed command ended by the integration's timer while it was being renewed: not
                # obeyed (`Expiry.lapse_not_obeyed`).
                events += self._lease_lapse(inputs, role.name, now_read)
                self.ledger.release(entity_id)
                self.renewal_owned.pop(role.name, None)
                continue
            foreign = command and self._foreign(role, claim, now_read)
            if foreign:
                # Another system's command on the role that holds the whole command: given up at once, and from now
                # on nothing is written to it or to the limits that act in it (`_gave_up`).
                events += self._gave_up(now, role.name, entity_id, now_read, foreign=True)
                self.ledger.give_up(entity_id, now_read, now, claim.intended)
                continue
            if (
                command and not self.own_command_told and role.name not in self.state.given_up
                and self._own_in_hand_back(role.name, now_read) and not self._known_command(role, claim, now_read)
            ):
                # Its own only by its kind (`_own_in_hand_back`): said in the change log, once a hand-back, so a
                # reading SpotNav could not place is seen and not only survived.
                self.own_command_told = True
                events.append(_event(now, "own_command", role.name, entity_id=entity_id, read=now_read))
            if (
                command and self.state.altered == role.name and self.state.phase == "active"
                and now_read is not None and now_read == self._fallback_values().get(role.name)
            ):
                # SpotNav's own command, its value set from outside, ended by the device's own expiry: handed back.
                events += self._begin_restore(now, f"altered_ended:{role.name}")
                continue
            if (
                command and not self._probing(inputs) and owned is not None and now_read is not None
                and self.state.phase == "active" and role.name not in self.state.given_up
            ):
                fallback = self._fallback_values().get(role.name)
                step = None if read is None else _tolerance(role, read)
                if (
                    fallback is not None and same(fallback, now_read, step) and same(owned, now_read, step) is False
                    and not same(claim.intended, now_read, step)
                ):
                    # The command lapsed by itself (a renewal that never landed): the device's own fallback, not
                    # someone else's change. Handed back and started again; blocked only on repeats. Never the
                    # fallback SpotNav wrote itself and awaits (a hold's peak cover, a change to the brand's normal
                    # state): the ledger confirms that one as any write of its own.
                    events += self._lapsed(now, role.name, entity_id, now_read)
                    self.ledger.release(entity_id)
                    self.renewal_owned.pop(role.name, None)
                    continue
            if self._probing(inputs) and role.name in self.control.watchdog_roles and claim.owned is not None:
                step = None if read is None else _tolerance(role, read)
                if now_read is not None and same(claim.owned, now_read, step) is False:
                    fallback = self._fallback_values().get(role.name)
                    if fallback is not None and same(fallback, now_read, step):
                        # The device's own documented fallback.
                        expiring = True
                    elif role.name not in self.diverged:
                        # Changed to something else in the silence: another writer, never the expiry. Left to the
                        # ledger's dwell as any outside change; the test ends on it.
                        self.diverged = (*self.diverged, role.name)
                        events.append(_event(now, "diverged", role.name, entity_id=entity_id, read=now_read))
            if (
                self.control.command_role is not None and role.name in self.control.mode_limits
                and role.name not in self.state.given_up and claim.owned is not None and now_read is not None
                and role.name in self.state.target and same(claim.owned, now_read, claim.step) is False
                and same(self.state.target[role.name], now_read, claim.step)
            ):
                # The command's own call set this limit to the value the action wants (Solis's force carries its
                # power and timeout): SpotNav's own write, owned again.
                self.ledger.intend(entity_id, self.state.target[role.name], now, step=claim.step)
            wrote = self.state.wrote.get(role.name)
            near = None if read is None else _tolerance(role, read)
            if (
                self.state.phase == "restoring" and claim.owned is not None and role.name in self.state.unshown
                and role.name not in self.state.given_up and wrote is not None and claim.intended != wrote
                and same(wrote, now_read, near) and same(claim.owned, now_read, near) is False
            ):
                # The write for the action, never read back, landed after the restore sent over it had read back:
                # SpotNav's own value, never someone else's change. Written back again, once: it has landed now.
                self.ledger.release(entity_id)
                self.state = replace(
                    self.state, unshown=_without(self.state.unshown, role.name),
                    confirmed=_without(self.state.confirmed, role.name),
                )
                events.append(_event(now, "late_write", role.name))
                continue
            event = self.ledger.observe(entity_id, now_read, now, expiring=expiring)
            if event is None:
                continue
            if event.kind == "expired":
                # The device's own fallback while the test renews nothing: not written again for the test's span.
                self.expired = (*self.expired, role.name)
                events.append(_event(now, "expired", role.name, entity_id=entity_id, read=event.read))
            elif event.kind == "confirmed":
                if role.name in self.state.unshown and event.intended == self.state.wrote.get(role.name):
                    # This write took after the one of the same value watched from before: that one is over. One of
                    # another value may still land.
                    self.state = replace(
                        self.state, unshown=_without(self.state.unshown, role.name),
                        late={
                            name: row for name, row in self.state.late.items()
                            if name != role.name or row.wrote != event.intended
                        },
                    )
                if self.state.pending == role.name or role.name in self.state.in_flight:
                    retries = {name: row for name, row in self.state.retries.items() if name != role.name}
                    self.state = replace(
                        self.state, pending=None if self.state.pending == role.name else self.state.pending,
                        in_flight=_without(self.state.in_flight, role.name), retries=retries,
                    )
                row = self.state.late.get(role.name)
                if self.state.phase == "restoring" and row is not None and row.seen and event.intended == row.restore:
                    # What landed is written over, and reads so: over, also where the role can only be read now (one
                    # idle as its switch is off).
                    self.state = replace(self.state, late={k: v for k, v in self.state.late.items() if k != role.name})
                if self.state.phase == "restoring" and role.name not in self.state.confirmed:
                    self.state = replace(self.state, confirmed=(*self.state.confirmed, role.name))
                events.append(_event(now, "confirmed", role.name, entity_id=entity_id, read=event.read))
            elif event.kind == "unconfirmed":
                if self.state.pending == role.name:
                    self.state = replace(self.state, pending=None)
                self.state = replace(self.state, in_flight=_without(self.state.in_flight, role.name))
                if role.name not in self.state.target or (
                    self.state.phase == "restoring" and event.intended != self.state.target.get(role.name)
                ):
                    # A write made for the action, still awaited when the hand-back began: no restore to retry,
                    # the role is judged afresh against its restore value. Likewise one for a role the action no
                    # longer sets.
                    events.append(_event(now, "not_taken", role.name, why="superseded", read=event.read))
                elif self._silent_since(inputs, claim.at):
                    events += self._silent_not_taken(now, role.name, "no_read_back", read=event.read)
                else:
                    events += self._not_taken(now, role.name, "no_read_back", read=event.read)
            elif command and self._own_in_hand_back(role.name, event.read):
                # The ledger's dwell ran out on SpotNav's own kind of command in a hand-back (one that waited long
                # before its stop could be written): not given up, its stop is still written. The claim ends, so the
                # write is judged afresh.
                self.ledger.release(entity_id)
            else:
                events += self._gave_up(now, role.name, entity_id, event.read)
        return events

    def _gave_up(self, now: datetime, role: str, entity_id: str, read: str | None, **detail: Any) -> list[dict[str, Any]]:
        """A role someone else changed: given up (never fought); an active part hands the rest back. The role that
        holds the whole command (`BrandControl.command_role`) takes the limits that act in it along: another system's
        command runs on them, so the hand-back writes none of them (`left_alone`, logged). Where SpotNav never wrote
        the command role in this command (a hold or a cover of the house by the limits alone, the owner changing the
        mode meanwhile), the limits SpotNav wrote are its own and are handed back: none would otherwise ever give a
        current at 0 A back."""
        given = (*self.state.given_up, role) if role not in self.state.given_up else self.state.given_up
        events: list[dict[str, Any]] = []
        if role == self.control.command_role:
            own_command = role in self.state.written
            left = tuple(
                name for name in self.control.mode_limits
                if name not in given and (own_command or name not in self.state.written)
            )
            given = (*given, *left)
            events.append(_event(now, "left_alone", role, roles=[role, *left]))
        self.state = replace(
            self.state, given_up=given,
            pending=None if self.state.pending in given else self.state.pending,
            in_flight=tuple(name for name in self.state.in_flight if name not in given),
        )
        events.insert(0, _event(now, "external", role, entity_id=entity_id, read=read, **detail))
        if role == self.control.command_role and self.state.phase == "active" and self._own_command_altered(role, read):
            # SpotNav's own command with a value set from outside (the power under its force): never fought. It stays
            # SpotNav's to end only for the fuse (`_begin_restore`); otherwise the device's own expiry ends it. The
            # action still runs, writing nothing, until the plan or a rule hands back.
            self.state = replace(self.state, altered=role)
            events.append(_event(now, "altered", role, read=read))
            return events
        if self.state.phase == "active":
            events += self._begin_restore(now, f"changed_outside_spotnav:{role}")
        return events

    def _foreign(self, role: Role, claim: Any, now_read: str | None) -> bool:
        """Whether the command role reads another system's command (`BrandControl.command_role`): a value that is none
        of SpotNav's for it: the one owned (also the one owned before the write awaited now), the one written or
        awaited, the one the action wants now, the one the action handed back last wanted
        (`ExecState.handed_command`: the hand-back's own values have replaced the target by then), the one found, or
        the device's documented fallback. Every write to the command's limits goes before or with the command
        (`mode_limits`, the command's own call), so SpotNav's own change of power reads as the value it wants, and
        its own call taken only in part as the value written before it.

        In a hand-back, a reading of SpotNav's own kind of command is never another system's either, whatever its
        value (`_own_in_hand_back`)."""
        if now_read is None or role.name in self.state.given_up:
            return False
        return not self._known_command(role, claim, now_read) and not self._own_in_hand_back(role.name, now_read)

    def _remember_own(self, now: datetime) -> None:
        """Note the command role's values SpotNav sets (wanted and written) and forget those older than
        `OWN_RECENT_S`."""
        name = self.control.command_role
        if name is None:
            return
        for value in (self.state.target.get(name), self.state.wrote.get(name)):
            if isinstance(value, str) and value:
                self.own_recent[value] = now
        self.own_recent = {
            value: at for value, at in self.own_recent.items() if (now - at).total_seconds() <= OWN_RECENT_S
        }

    def _known_command(self, role: Role, claim: Any, now_read: str | None) -> bool:
        """Whether the command role reads one of the values SpotNav knows as its own (`_foreign`'s list), as against
        one that is its own only by its kind in a hand-back (`_own_in_hand_back`): that one is said in the change
        log (`own_command`). A value SpotNav itself set for it within `OWN_RECENT_S` is its own too: a slow poll
        reads a power a step or two behind SpotNav's own quick changes (issue 44)."""
        state = self.state
        return now_read in {
            claim.intended, claim.owned, self.renewal_owned.get(role.name), state.target.get(role.name),
            state.wrote.get(role.name), state.handed_command.get(role.name), state.restore_values.get(role.name),
            self._fallback_values().get(role.name),
        } or (role.name == self.control.command_role and now_read in self.own_recent)

    def _own_in_hand_back(self, name: str, now_read: str | None) -> bool:
        """Whether, in a hand-back, the command role reads a command of the kind SpotNav itself started
        (`_own_command_altered`: Solis's force still a charge, only its power none of the values SpotNav knows): the
        hand-back then ends it, as it ends its own command, and never gives it up.

        The safety net under `ExecState.handed_command`. A hand-back that gives the command up writes nothing and is
        done in the same look, so nothing of SpotNav's looks at the plant afterwards: no retry, no near-fuse rule
        (`HandBack._near_fuse` needs a hand-back that is not done), while the command SpotNav started runs on until
        its own expiry, and for good where it has none. That is the worst outcome near the fuse, and it is the
        outcome of every mistake in telling SpotNav's values from someone else's (issue 33: a charge lowered for the
        fuse, handed back a look later, charged on for five minutes with under 1 A of headroom).

        So for every hand-back, not only the fuse's: the command was started by SpotNav and is of the kind it
        started, so ending it only takes away what SpotNav itself asked the plant to do (the stop, the brand's
        normal state), it is one write within the restore's own bounded retries, never a fight, and a plan that
        ends a charge wants it ended as much as the fuse does. What another system may have changed under it is
        judged role by role as before: each limit against the ledger, never written over where it reads someone
        else's value. A command of another kind (a discharge where SpotNav charged), and one SpotNav saw altered
        while its action ran and gave up then (`ExecState.altered`, ended only for the fuse), stay someone else's."""
        return self.state.phase == "restoring" and self._own_command_altered(name, now_read)

    def _command_unread(self, inputs: ExecInputs) -> bool:
        """Whether a hand-back waits for a first reading of the command role (`BrandControl.command_role`) before it
        writes anything: after a restart the integration may not have read the plant yet, and a command found then
        may be another system's (`_foreign` judges it once it reads). Never for a hand-back begun for the fuse; and
        not in a look in which a near fuse hurries the hand-back while the battery's power shows that the command
        may still run (`HandBack._hurry`). Not for a command role SpotNav never wrote in this command (a hold or a
        cover of the house by the limits alone): nothing of SpotNav's stands in it, and an unread role never written
        is never written back (`_satisfied`); unless a limit would then be written blind (`_command_never_written`). Bounded by the expiry window of the action handed back
        (`BrandControl.expiry_by_action`, else `expiry`): past it SpotNav's own command has ended by itself, and the
        command and its limits are left as they are (`left_alone`), nothing written blind. An action without such a
        window (a FoxESS grid charge in Back-up stays until written) waits until the role reads: giving up there
        would leave SpotNav's own command running for good."""
        state = self.state
        name = self.control.command_role
        if (
            name is None or name in state.given_up or name not in state.target or state.reason in _FUSE_REASONS
            or self._fuse_blind or self._command_never_written()
        ):
            self.command_wait_since, self.command_wait_told = None, False
            return False
        read = inputs.reads.get(name)
        if reading(self.control.role(name), None if read is None else read.state) is not None:
            self.command_wait_since, self.command_wait_told = None, False
            return False
        since = self.command_wait_since or inputs.now
        self.command_wait_since = since
        if not self.command_wait_told and (inputs.now - since).total_seconds() >= COMMAND_WAIT_TELL_S:
            self.command_wait_told = True
            _LOGGER.warning(
                "SpotNav battery control: the %s of the home battery (%s) has not read for %d minutes; SpotNav waits"
                " to hand it back and writes nothing blind meanwhile. Set it to %s by hand if it stays unreadable",
                name.replace("_", " "), state.entities.get(name), int((inputs.now - since).total_seconds() // 60),
                state.restore_values.get(name),
            )
        window_s = self.control.expiry_by_action.get(state.leaving or state.action or "", self.control.expiry).window_s
        if not window_s or (inputs.now - since).total_seconds() < window_s:
            return True
        left = tuple(item for item in (name, *self.control.mode_limits) if item not in state.given_up)
        self.state = replace(state, given_up=(*state.given_up, *left))
        self.command_wait_since, self.command_wait_told = None, False
        return False

    def _command_never_written(self) -> bool:
        """Whether a hand-back need not wait for the command role to read because SpotNav never wrote it in this
        command (a FoxESS hold or cover of the house by the limits alone): only where it would write no limit blind
        either. A limit handed back to the brand's normal state whatever it was found at (`Role.restored` off, Solis's
        powers at 0) that SpotNav did not write in this command would be written over whatever runs now, maybe
        another system's command: the hand-back then waits for the command role as before."""
        state = self.state
        name = self.control.command_role
        if name is None or name in state.written:
            return False
        return all(
            limit in state.written or limit in state.given_up or self.control.role(limit).restored
            for limit in self.control.mode_limits
        )

    def command_by_hand(self, now: datetime) -> tuple[str, ...]:
        """The command role a hand-back has waited on for `COMMAND_WAIT_TELL_S` or more (`_command_unread`): the
        card's by-hand line names it with the value to set. Empty once it reads (or nothing waits)."""
        since = self.command_wait_since
        name = self.control.command_role
        if since is None or name is None or (now - since).total_seconds() < COMMAND_WAIT_TELL_S:
            return ()
        return (name,)

    def _own_command_altered(self, name: str, now_read: str | None) -> bool:
        """Whether a foreign reading of the command role is SpotNav's own command with another value (its kind, the
        text before `:`, is the one SpotNav owns: Solis's 43135 still SpotNav's, only the power moved from outside)."""
        claim_owned = self.renewal_owned.get(name) or self.state.wrote.get(name)
        return (
            now_read is not None and claim_owned is not None
            and str(now_read).partition(":")[0] == str(claim_owned).partition(":")[0]
            and str(now_read).partition(":")[0] != str(self._fallback_values().get(name)).partition(":")[0]
        )

    def _lapse_read(
        self, inputs: ExecInputs, role: Role, read: RoleRead | None, now_read: str | None, intended: Any, owned: Any,
    ) -> bool:
        """Whether a renewed role reads its documented fallback (`Expiry.fallback_values`) while SpotNav's own command
        runs on a recipe whose lapse is a command not obeyed (`Expiry.lapse_not_obeyed`): never in the expiry test,
        never a fallback SpotNav wrote itself or awaits (a hold's peak cover, a discharge to the house), never a role
        given up."""
        expiry = self.control.expiry
        if (
            not expiry.lapse_not_obeyed or self._probing(inputs) or self.state.phase != "active"
            or role.name not in expiry.renewed_roles or role.name in self.state.given_up
            or owned is None or now_read is None or not self._lease_renewed(inputs.now)
        ):
            return False
        fallback = dict(expiry.fallback_values).get(role.name)
        step = None if read is None else _tolerance(role, read)
        return (
            fallback is not None and same(fallback, now_read, step) is True and same(owned, now_read, step) is False
            and not same(intended, now_read, step)
        )

    def _lease_renewed(self, now: datetime) -> bool:
        """Whether SpotNav's own timed command should still run by its last write or renewal (`watchdog_at`, within
        the lease's `Expiry.window_s`). A lapse after SpotNav itself stopped renewing (its readings lost, a write held
        back) is the lease doing what it is for, not a command not obeyed."""
        at, window = self.state.watchdog_at, self.control.expiry.window_s
        return at is not None and window is not None and (now - at).total_seconds() < window

    def _lease_lapse(self, inputs: ExecInputs, role: str | None, read: str | None) -> list[dict[str, Any]]:
        """SpotNav's own timed command lapsed (`_lapse_read` for `role`, or the integration's word,
        `ExecInputs.lease_lapsed`, with `role` `None`) on a recipe whose lapse is a command not obeyed: logged, handed
        back and the control blocked (`not_obeyed:<action>:expired`), never started again by itself. Nothing in the
        expiry test (its fallback is the test's), outside a running command, or on any other recipe."""
        if role is None and not (
            inputs.lease_lapsed and self.control.expiry.lapse_not_obeyed and not self._probing(inputs)
            and self.state.phase == "active" and self._lease_renewed(inputs.now)
        ):
            return []
        now = inputs.now
        action = self.state.action or ""
        self.state = replace(
            self.state, pending=None if self.state.pending == role else self.state.pending,
            in_flight=self.state.in_flight if role is None else _without(self.state.in_flight, role),
        )
        detail: dict[str, Any] = {} if role is None else {"read": read}
        events = [_event(now, "lease_lapsed", role or "integration", **detail)]
        return events + self._begin_restore(now, f"not_obeyed:{action}:expired")

    def _lapsed(self, now: datetime, role: str, entity_id: str, read: str | None) -> list[dict[str, Any]]:
        """The command lapsed by itself (`BrandControl.command_role` read at its documented fallback while it runs):
        handed back and started again after the re-arm, unless it lapsed `LAPSES_A_DAY` times today."""
        lapses = self.state.lapses_today + 1
        self.state = replace(
            self.state, lapses_today=lapses, pending=None if self.state.pending == role else self.state.pending,
            in_flight=_without(self.state.in_flight, role),
        )
        events = [_event(now, "lapsed", role, entity_id=entity_id, read=read, lapses_today=lapses)]
        why = "lapsed_repeatedly" if lapses >= LAPSES_A_DAY else "lapsed"
        return events + self._begin_restore(now, f"{why}:{role}")

    def _precheck(self, inputs: ExecInputs) -> list[dict[str, Any]]:
        """Re-read the role about to be written: if it is not what SpotNav expects (the value it owns, or for a role
        not written yet the value found at enter) someone else changed it: give it up instead of writing over it.
        A reading that is no reading (unknown, unavailable) is no evidence and never stops a write."""
        events: list[dict[str, Any]] = []
        for _ in self.control.roles:
            state = self.state
            if state.phase not in ("active", "restoring") or state.pending is not None:
                break
            name = self._next_role(state, inputs)
            if name is None:
                break
            if self._capped(state, inputs, name):
                break
            role = self.control.role(name)
            read = inputs.reads.get(name)
            entity_id = state.entities.get(name)
            if role.method == "button" or read is None or entity_id is None:
                break
            if self._unanswered_after_restart(role, read):
                break
            claim = self.ledger.claim(entity_id)
            if claim is not None and claim.owned is not None:
                expected: str | None = claim.owned
            elif name not in state.written and name in state.snapshot:
                expected = reading(role, state.snapshot[name])
            elif self._restores_own_only(state, name):
                # No claim (the ledger lost or released it): SpotNav's own value or the one found; anything else
                # someone else set meanwhile, never written back over (`BrandControl.restore_own_only`).
                now_read = reading(role, read.state)
                ours = (state.wrote.get(name), state.restore_values.get(name))
                if now_read is None or any(
                    value is not None and same(value, now_read, _tolerance(role, read)) for value in ours
                ):
                    break
                events += self._gave_up(inputs.now, name, entity_id, now_read, why="changed_while_not_owned")
                continue
            else:
                break
            if expected is None:
                break
            now_read = reading(role, read.state)
            if same(expected, now_read, _tolerance(role, read)) is not False:
                break
            if state.phase == "restoring" and self._answer_owed(role) and now_read == state.target.get(name):
                # The role reads what the hand-back is about to request, on a sensor that may show what was saved
                # before SpotNav's own request: no one else's change, and the same request sent again harms no one.
                break
            if name == self.control.command_role and claim is not None and not self._foreign(role, claim, now_read):
                # The command reads one of SpotNav's own values (its own change of power, written before the command's
                # call): no one else's. Nor is one of SpotNav's own kind in a hand-back (`_own_in_hand_back`): its
                # stop is written.
                break
            if claim is not None:
                self.ledger.give_up(entity_id, now_read, inputs.now, state.target.get(name, expected))
            events += self._gave_up(
                inputs.now, name, entity_id, now_read, expected=expected, why="changed_before_write"
            )
        return events
