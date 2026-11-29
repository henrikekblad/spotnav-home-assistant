"""Which entity a hold was taken on, so a rename is followed and another device is never taken for it.

An entity id alone does not say which device it is: a rename changes it, and the household often gives a new device
the old one's id. The entity registry's own id (`registry_id`) stays the same over a rename, also one made while the
site is not loaded, and Home Assistant gives it back to a removed entity its integration adds again within 30 days. So
it is kept with the hold. The rename event would say the same only while SpotNav listens, and nothing of a new device
under an old id. An entity without a registry entry cannot be renamed in Home Assistant: its id is all there is to
know it by, and one held before its registry id was kept is the entity of its id.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er


@dataclass(frozen=True, slots=True)
class EntityRef:
    entity_id: str
    registry_id: str | None = None

    @classmethod
    def of(cls, hass: HomeAssistant, entity_id: str) -> EntityRef:
        entry = er.async_get(hass).async_get(entity_id)
        return cls(entity_id, None if entry is None else entry.id)

    @classmethod
    def from_stored(cls, entity_id: Any, registry_id: Any) -> EntityRef | None:
        if not isinstance(entity_id, str) or "." not in entity_id:
            return None
        return cls(entity_id, registry_id if isinstance(registry_id, str) else None)

    def where(self, hass: HomeAssistant) -> str | None:
        """The entity's id now, `None` while it is not in the registry it was in (another may have its id)."""
        if self.registry_id is None:
            return self.entity_id
        entry = er.async_get(hass).entities.get_entry(self.registry_id)
        return None if entry is None else entry.entity_id

    def follow(self, hass: HomeAssistant, entity_id: str) -> EntityRef | None:
        """The same entity as `entity_id` names it now, `None` where `entity_id` is another one. An id that names
        nothing while the entity is gone from the registry is still the entity's."""
        found = EntityRef.of(hass, entity_id)
        if self.registry_id is None:
            return found if entity_id == self.entity_id else None
        if found.registry_id is not None:
            return found if found.registry_id == self.registry_id else None
        gone = entity_id == self.entity_id and hass.states.get(entity_id) is None and self.where(hass) is None
        return self if gone else None
