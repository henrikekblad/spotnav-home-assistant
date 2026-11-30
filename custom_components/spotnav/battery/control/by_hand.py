"""What a hand-back would write, as the person must set it by hand, and the lasting message for a site that was turned
off (its entry disabled) while SpotNav still held the plant's settings.

A disabled entry has no next start, so nothing writes the values back until it is enabled again. The message is a
Repairs issue kept by Home Assistant itself (`is_persistent`): it shows while the entry is disabled, also after a
restart, and is deleted once a start of the site has handed everything back, or with the site's entry when it is
removed (handed back or not: the kept store and the log still say what is held). It is not made when Home Assistant stops or the entry is reloaded: the start that follows hands back before
anything else, and where that fails the card's checklist says what to set (`Status._restore_by_hand`)."""

from __future__ import annotations

import contextlib
from collections.abc import Iterable

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from ...const import BATTERY_SET_BY_HAND_ISSUE, DOMAIN
from ..commands import FOLLOWS_MAX, NORMAL
from ..executor import Executor, restore_order
from .helpers import _float


def by_hand_rows(hass: HomeAssistant, executor: Executor, names: Iterable[str]) -> list[str]:
    """`<entity_id>=<value>` for each of `names` the hand-back of `executor` has a value for, in its order."""
    state = executor.state
    wanted = list(names)
    normal = NORMAL.get(executor.control.brand, {})
    order = [name for name in restore_order(executor.control, state.action) if name in wanted]
    order += [name for name in wanted if name not in order]
    rows = []
    for name in order:
        entity_id = state.entities.get(name)
        value = state.restore_values.get(name, normal.get(name))
        if entity_id is not None and value == FOLLOWS_MAX:
            # Found following its own maximum (`Role.follows_max`): the number to set is that maximum, as the
            # hand-back writes it (`resolve_follows_max`); the recipe's word stays only where none is shown.
            shown = hass.states.get(entity_id)
            maximum = None if shown is None else _float(shown.attributes.get("max"))
            value = value if maximum is None else maximum
        if entity_id is not None and value is not None:
            text = ("on" if value else "off") if isinstance(value, bool) else (
                f"{value:g}" if isinstance(value, float) else str(value)
            )
            rows.append(f"{entity_id}={text}")
    return rows


def held_rows(hass: HomeAssistant, executors: Iterable[Executor | None]) -> list[str]:
    """Every value still to hand back of the executors that hold a snapshot (the battery's, the export limit's)."""
    rows: list[str] = []
    for executor in executors:
        if executor is not None and executor.state.holds_snapshot:
            rows += by_hand_rows(hass, executor, executor.state.entities)
    return rows


def issue_id(entry_id: str) -> str:
    return f"{BATTERY_SET_BY_HAND_ISSUE}_{entry_id}"


def tell(hass: HomeAssistant, entry_id: str, site: str, rows: list[str]) -> None:
    """The lasting message: the site's name and each entity with the value to set. Never raises."""
    if not rows:
        return
    with contextlib.suppress(Exception):
        ir.async_create_issue(
            hass, DOMAIN, issue_id(entry_id), is_fixable=False, is_persistent=True, severity=ir.IssueSeverity.WARNING,
            translation_key=BATTERY_SET_BY_HAND_ISSUE,
            translation_placeholders={"site": site, "values": ", ".join(rows)},
        )


def clear(hass: HomeAssistant, entry_id: str) -> None:
    """The message is done (nothing of the site's is held any more). Never raises."""
    with contextlib.suppress(Exception):
        ir.async_delete_issue(hass, DOMAIN, issue_id(entry_id))
