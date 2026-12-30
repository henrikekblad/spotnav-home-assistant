"""A child device (Home Assistant 2026.12, `dr.ChildDeviceEntry`) has no maker, model, firmware or device above of its
own: `device_facts` reads them from its main device, and never reads a main-device-only attribute on the child (which
would log a deprecation warning and give the empty default)."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav.device_facts import (
    all_devices,
    device_above,
    device_fact,
    devices_below,
    is_child_device,
    main_device,
)
from custom_components.spotnav.pool.detect import read_seen

needs_child_devices = pytest.mark.skipif(
    not hasattr(dr, "ChildDeviceEntry") or not hasattr(dr.DeviceRegistry, "async_get_or_create_child"),
    reason="this Home Assistant has no child devices (added in 2026.12)",
)


def _child_device_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if "ChildDeviceEntry" in record.getMessage()]


def _main_and_child(hass, domain: str = "tuya_local"):
    entry = MockConfigEntry(domain=domain)
    entry.add_to_hass(hass)
    devices = dr.async_get(hass)
    above = devices.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(domain, "gateway")})
    main = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(domain, "pump")},
        manufacturer="Madimack",
        model="Eco 9kW",
        sw_version="1.2.3",
        via_device_id=above.id,
    )
    child = devices.async_get_or_create_child(
        config_entry_id=entry.entry_id, identifiers={(domain, "pump_heater")}, name="Heater", parent_device_id=main.id
    )
    return entry, devices, above, main, child


@needs_child_devices
async def test_a_child_devices_facts_come_from_its_main_device_without_a_warning(hass, caplog) -> None:
    _entry, devices, above, main, child = _main_and_child(hass)
    assert is_child_device(child) and not is_child_device(main)
    assert main_device(devices, child) is main and main_device(devices, main) is main
    assert device_fact(devices, child, "manufacturer") == "Madimack"
    assert device_fact(devices, child, "model") == "Eco 9kW"
    assert device_fact(devices, child, "sw_version") == "1.2.3"
    assert device_above(child) == main.id
    assert device_above(main) == above.id
    assert [device.id for device in devices_below(devices, main.id)] == [child.id]
    assert [device.id for device in devices_below(devices, above.id)] == [main.id]
    assert child.id in {device.id for device in all_devices(devices)}
    assert _child_device_warnings(caplog) == []


@needs_child_devices
async def test_a_child_whose_main_device_is_gone_has_no_facts(hass) -> None:
    _entry, devices, _above, main, child = _main_and_child(hass)
    stale = SimpleNamespace(async_get=lambda _id: None)
    assert main_device(stale, child) is None  # type: ignore[arg-type]
    assert device_fact(stale, child, "manufacturer", "none") == "none"  # type: ignore[arg-type]
    assert device_fact(devices, None, "model") is None
    assert device_above(None) is None
    assert main.id  # the main device itself is untouched


def test_a_main_device_and_a_stand_in_are_read_as_they_are() -> None:
    """Without child devices (or a stand-in device in a test) every entry is read as it always was."""
    device = SimpleNamespace(manufacturer="Zaptec", via_device_id="inst")
    registry = SimpleNamespace(devices=[device])
    assert not is_child_device(device)
    assert device_fact(registry, device, "manufacturer") == "Zaptec"  # type: ignore[arg-type]
    assert device_fact(registry, device, "model") is None  # type: ignore[arg-type]
    assert device_above(device) == "inst"
    assert device_above(SimpleNamespace(via_device_id="")) is None
    assert devices_below(registry, "inst") == [device]  # type: ignore[arg-type]
    assert list(all_devices(registry)) == [device]  # type: ignore[arg-type]


@needs_child_devices
async def test_pool_detection_reads_the_main_devices_maker_and_model_for_a_child(hass, caplog) -> None:
    entry, _devices, _above, _main, child = _main_and_child(hass)
    pump = er.async_get(hass).async_get_or_create(
        "climate", "tuya_local", "pool_1", device_id=child.id, translation_key="pool_heatpump", config_entry=entry
    )
    hass.states.async_set(pump.entity_id, "heat", {"hvac_modes": ["off", "heat"]})
    seen = {item.entity_id: item for item in read_seen(hass)}
    assert seen[pump.entity_id].manufacturer == "Madimack"
    assert seen[pump.entity_id].model == "Eco 9kW"
    assert _child_device_warnings(caplog) == []


#: Main-device-only attributes no other SpotNav object has: any read of one outside `device_facts.py` is a read on a
#: registry entry that a child device would turn into a warning and an empty default. (`manufacturer` and `model` are
#: left out: SpotNav's own detection records carry them too.)
_REGISTRY_ONLY = re.compile(
    r"\.(via_device_id|sw_version|hw_version|model_id|serial_number|configuration_url|entry_type|connections)\b"
    r"|getattr\([^)]*[\"'](manufacturer|model|via_device_id|sw_version|hw_version|model_id|serial_number"
    r"|configuration_url|entry_type|connections)[\"']"
)


def test_no_main_device_only_attribute_is_read_outside_device_facts() -> None:
    package = Path(__file__).resolve().parent.parent / "custom_components" / "spotnav"
    found = [
        f"{path.relative_to(package)}:{number}: {line.strip()}"
        for path in sorted(package.rglob("*.py"))
        if path.name != "device_facts.py"
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _REGISTRY_ONLY.search(line)
    ]
    assert found == []
