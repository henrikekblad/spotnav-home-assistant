"""An entity renamed while SpotNav holds it is followed by its unique id.

The executor keeps each control it wrote by its entity id (`ExecState.entities`): that is what a hand-back writes. A
person may rename an entity meanwhile; Home Assistant then has no entity under the old id, and a service call that
names it does nothing and raises nothing. So the shell keeps, beside each held id, where the registry had it (domain,
platform, unique id and config entry), and before every step asks the registry what that entry is called now. Only
the very same registry entry is followed: the same unique id on the same platform, still of the same config entry.
An entity of another config entry or another plant is never taken for it; one that is gone from the registry is left
as it is (the hand-back then fails as before and says what to set by hand).

Ids held from before this was kept (an older store) are looked up as they are met; one renamed before that cannot be
followed. An older version reads the store without this key and loses nothing by it."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from ..executor import Executor

#: The store's key: entity id -> [domain, platform, unique id, config entry id].
ENTITY_UIDS = "entity_uids"


def load(raw: Any) -> dict[str, list[str]]:
    """The stored rows that are well formed (storage is untrusted)."""
    if not isinstance(raw, dict):
        return {}
    return {
        entity_id: list(row) for entity_id, row in raw.items()
        if isinstance(entity_id, str) and isinstance(row, list) and len(row) == 4
        and all(isinstance(item, str) for item in row)
    }


def follow(
    hass: HomeAssistant, executors: Iterable[Executor | None], uids: dict[str, list[str]], *, prune: bool = True
) -> list[tuple[str, str]]:
    """Follow every held entity that was renamed (see the module) and note where each held entity is in the registry;
    rows of entities none of `executors` holds are dropped (`prune`). `uids` is updated in place. The renames made,
    old id and new."""
    registry = er.async_get(hass)
    renamed: list[tuple[str, str]] = []
    held: set[str] = set()
    for executor in executors:
        if executor is None:
            continue
        for entity_id in executor.held_entities():
            row = uids.get(entity_id)
            if row is None:
                entry = registry.async_get(entity_id)
                if entry is not None and entry.config_entry_id is not None:
                    uids[entity_id] = [entry.domain, entry.platform, entry.unique_id, entry.config_entry_id]
                held.add(entity_id)
                continue
            domain, platform, unique_id, config_entry_id = row
            now_id = registry.async_get_entity_id(domain, platform, unique_id)
            entry = None if now_id is None else registry.async_get(now_id)
            if now_id is None or now_id == entity_id or entry is None or entry.config_entry_id != config_entry_id:
                held.add(entity_id)
                continue
            if executor.follow_rename(entity_id, now_id):
                renamed.append((entity_id, now_id))
            uids[now_id] = row
            uids.pop(entity_id, None)
            held.add(now_id)
    if prune:
        for entity_id in [key for key in uids if key not in held]:
            del uids[entity_id]
    return renamed
