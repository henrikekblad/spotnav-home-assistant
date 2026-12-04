"""Small helpers shared by the executor's parts: an event row, whether a hand-back's reason blocks, and the site's
writes today."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .const import _BLOCKING_PREFIXES, _FUSE_REASONS
from ..commands import Role
from .state import ExecInputs, ExecState, RoleRead


def _event(now: datetime, kind: str, reason: str, **detail: Any) -> dict[str, Any]:
    return {"at": now.isoformat(), "kind": kind, "reason": reason} | detail


def _blocking(reason: str) -> bool:
    return reason.startswith(_BLOCKING_PREFIXES)


def _for_fuse(state: ExecState) -> bool:
    """Whether a hand-back is written as one for the fuse, its roles at once: begun for it (`_FUSE_REASONS`), or
    hurried by a fuse that got near while it ran (`ExecState.fuse_near`)."""
    return state.reason in _FUSE_REASONS or state.fuse_near


def _idle(role: Role, read: RoleRead | None) -> bool:
    """Whether a role reads idle as its switch is off (`Role.idle_when`): the plant is out of the command the role
    belongs to, and the role does not read back."""
    return bool(role.idle_when) and read is not None and read.state in role.idle_when


def _owed(state: ExecState, role: Role, read: RoleRead | None) -> bool:
    """In a hand-back for the fuse, whether `role` is written back whatever it reads: a role whose write for the
    action never read back (`ExecState.unshown`), until its restore has read back in this hand-back
    (`ExecState.confirmed`). The plant may have taken the action's write already, or may take it yet, and what the
    role reads now does not tell; a restore whose call failed is owed again when its retry falls due. Never a role
    that reads idle as its switch is off (`_idle`): it needs no write and would never read one back."""
    name = role.name
    return (
        state.phase == "restoring" and _for_fuse(state) and name in state.unshown and name in state.target
        and name not in state.confirmed and state.wrote.get(name) != state.target[name] and not _idle(role, read)
    )


def _without(names: tuple[str, ...], name: str) -> tuple[str, ...]:
    return tuple(item for item in names if item != name)


def _writes_today(state: ExecState, inputs: ExecInputs) -> int:
    """The site's writes today: this instance's and the other's (the cap is shared)."""
    return state.writes_today + max(inputs.other_writes_today, 0)
