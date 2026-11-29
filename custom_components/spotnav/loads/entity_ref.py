"""Which entity a hold was taken on, so a rename is followed and another device is never taken for it.

An entity id alone does not say which device it is: a rename changes it, and the household often gives a new device
the old one's id. The entity registry's own id (`registry_id`) stays the same over a rename, also one made while the
site is not loaded, and Home Assistant gives it back to a removed entity its integration adds again within 30 days. So
it is kept with the hold. The rename event would say the same only while SpotNav listens, and nothing of a new device
under an old id. An entity without a registry entry cannot be renamed in Home Assistant: its id is all there is to
know it by, and one held before its registry id was kept is the entity of its id.

`EntityRef` is one entity; `Device` is what a load's holds are on (`loads/hold_part.py`): its entities by role and how
it is set.
"""

from __future__ import annotations

from collections.abc import Mapping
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


@dataclass(frozen=True, slots=True)
class Device:
    """How a device is set (a spa's or a sauna's family, a pool heat pump's shape) and its entities by role."""

    how: str
    refs: dict[str, EntityRef]

    @classmethod
    def of(cls, hass: HomeAssistant, how: str, **entities: str | None) -> Device:
        return cls(how, {role: EntityRef.of(hass, entity_id) for role, entity_id in entities.items() if entity_id})

    def stored(self) -> dict[str, Any]:
        return {
            "how": self.how,
            "entities": {
                role: {"entity_id": ref.entity_id, "registry_id": ref.registry_id} for role, ref in self.refs.items()
            },
        }

    @classmethod
    def from_stored(cls, raw: Any) -> Device | None:
        """`None` where it is not all there: half of a device is none."""
        if not isinstance(raw, Mapping) or not isinstance(how := raw.get("how"), str):
            return None
        entities = raw.get("entities")
        refs: dict[str, EntityRef] = {}
        for role, item in entities.items() if isinstance(entities, Mapping) else ():
            ref = EntityRef.from_stored(item.get("entity_id"), item.get("registry_id")) if isinstance(item, Mapping) else None
            if not isinstance(role, str) or ref is None:
                return None
            refs[role] = ref
        return cls(how, refs) if refs else None

    def follow(self, hass: HomeAssistant, other: Device) -> Device | None:
        """The same device with its entities as `other` names them now, `None` where `other` is another one."""
        if self.how != other.how or set(self.refs) != set(other.refs):
            return None
        refs = {role: found for role, ref in self.refs.items() if (found := ref.follow(hass, other.refs[role].entity_id))}
        return Device(self.how, refs) if len(refs) == len(self.refs) else None

    def ids(self, hass: HomeAssistant) -> dict[str, str]:
        """Each role's id now. One gone from the registry gets an id that nothing has (its registry id), so it reads as
        one that cannot be reached, and never as another entity under its old id."""
        return {
            role: ref.where(hass) or f"{ref.entity_id.split('.', 1)[0]}.{ref.registry_id}" for role, ref in self.refs.items()
        }
