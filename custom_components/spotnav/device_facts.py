"""What a device registry entry says about its device, for a main device and a child device alike.

Home Assistant 2026.12 added child devices (`dr.ChildDeviceEntry`): a part of a main device, with a
`parent_device_id` and none of a main device's own facts (maker, model, firmware, the device it sits under, its
connections). Reading one of those on a child logs a deprecation warning and gives the empty default, so a
charger, battery or heat pump that its integration registers as a child would lose its maker and the device above it.

Every read of a main-device-only fact therefore goes through here: on a main device it is read as it always was; on
a child it is read from the main device the child belongs to (`main_device`). The device above is the main device's
`via_device_id`, and the parent for a child (`device_above`). Nothing here reads a main-device-only attribute on a
child, so no warning is ever logged; on a Home Assistant without child devices every entry is read as it is.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from homeassistant.helpers import device_registry as dr

#: The child device class, where this Home Assistant has one (2026.12 and later).
_CHILD_DEVICE: type | None = getattr(dr, "ChildDeviceEntry", None)

#: How many parents a child device is followed up through, at most: a child's parent is a main device today; the
#: bound only keeps a broken registry from looping.
_MAX_HOPS = 4


def is_child_device(entry: Any) -> bool:
    """Whether `entry` is a child device registry entry (never on a Home Assistant without child devices)."""
    return _CHILD_DEVICE is not None and isinstance(entry, _CHILD_DEVICE)


def _parent_id(entry: Any) -> str | None:
    parent = entry.parent_device_id
    return parent if isinstance(parent, str) and parent else None


def main_device(registry: dr.DeviceRegistry, entry: Any) -> Any:
    """The main device `entry` belongs to: `entry` itself unless it is a child device, else its parent, followed up;
    `None` for no entry, or a child whose parent is gone."""
    for _ in range(_MAX_HOPS):
        if entry is None or not is_child_device(entry):
            return entry
        parent = _parent_id(entry)
        entry = None if parent is None else registry.async_get(parent)
    return None


def device_fact(registry: dr.DeviceRegistry, entry: Any, name: str, default: Any = None) -> Any:
    """A main-device-only fact (`manufacturer`, `model`, `sw_version`, ...) of `entry`, read from its main device;
    `default` where there is no device."""
    device = main_device(registry, entry)
    return default if device is None else getattr(device, name, default)


def device_above(entry: Any) -> str | None:
    """The id of the device `entry` sits under: a child device's parent, a main device's `via_device_id`; `None` for
    none."""
    if entry is None:
        return None
    if is_child_device(entry):
        return _parent_id(entry)
    via = getattr(entry, "via_device_id", None)
    return via if isinstance(via, str) and via else None


def devices_below(registry: dr.DeviceRegistry, device_id: str) -> list[Any]:
    """The devices that sit under `device_id`: the main devices that name it as `via_device_id`, then its child
    devices."""
    found: list[Any] = [device for device in registry.devices if getattr(device, "via_device_id", None) == device_id]
    found.extend(child for child in child_devices(registry) if _parent_id(child) == device_id)
    return found


def child_devices(registry: dr.DeviceRegistry) -> Iterable[Any]:
    """Every child device (none on a Home Assistant without them)."""
    return [device for device in getattr(registry, "child_devices", ()) if is_child_device(device)]


def all_devices(registry: dr.DeviceRegistry) -> Iterable[Any]:
    """Every main device, then every child device (none on a Home Assistant without them)."""
    yield from registry.devices
    yield from child_devices(registry)
