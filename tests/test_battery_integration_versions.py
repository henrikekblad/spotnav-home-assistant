"""The battery integrations' known bad releases (`battery/integration_versions.py`): a version in a bad range is
named in the checklist with the release to update to, carried in the diagnostics and the tester's report, and where
it breaks the control's own entities control waits as shadow only; reading goes on, and a version that cannot be
read flags nothing."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.battery import integration_versions as versions
from custom_components.spotnav.battery.control import BatteryControl, TrialRefused
from custom_components.spotnav.battery.integration_versions import (
    NEED_TOO_OLD,
    NEED_UPDATE,
    VersionFloor,
    below,
    parse,
    version_flag,
)
from custom_components.spotnav.battery.tester import battery_block
from tests.test_battery_control import _site, _started

pytestmark = pytest.mark.usefixtures("offline_relay")


def test_versions_parse_by_their_numbers_and_a_pre_release_is_older_than_its_release() -> None:
    assert parse("2026.11.04") == parse("2026.11.4") == ((2026, 11, 4), False)
    assert parse("v4.6.0") == ((4, 6), False)
    assert parse("2.0.4b2") == ((2, 0, 4), True)
    assert parse("unknown") is None and parse(None) is None and parse("") is None
    assert below("2026.11.03", "2026.11.04") and not below("2026.11.04", "2026.11.4")
    assert below("2.0.4b2", "2.0.4") and not below("2.0.5b1", "2.0.4") and not below("2.0.10", "2.0.4")
    assert below("dev", "2.0.4") is None


def test_a_flag_is_only_in_the_bad_range_of_its_own_integration() -> None:
    floors = (VersionFloor("demo", "2.3.4", blocks=True, bad_from="2.2.0"),)
    assert version_flag("demo", "2.1.9", floors) is None
    assert version_flag("demo", "2.2.0", floors).need == f"{NEED_TOO_OLD}:demo:2.3.4"
    assert version_flag("demo", "2.3.3", floors).blocks
    assert version_flag("demo", "2.3.4", floors) is None
    assert version_flag("other", "2.2.0", floors) is None
    # Not readable: nothing flagged, nothing held back.
    assert version_flag("demo", None, floors) is None and version_flag("demo", "custom", floors) is None
    assert version_flag("demo", "1.0", (VersionFloor("demo", "2.0", blocks=False),)).need == f"{NEED_UPDATE}:demo:2.0"


def test_solax_modbus_before_2026_11_04_is_flagged_and_control_is_not_held_back() -> None:
    flag = version_flag("solax_modbus", "2026.11.03")
    assert flag is not None and not flag.blocks and flag.need == f"{NEED_UPDATE}:solax_modbus:2026.11.04"
    assert version_flag("solax_modbus", "2026.11.4") is None


def _floors(monkeypatch: pytest.MonkeyPatch, *, blocks: bool) -> None:
    """The owner's plant's integration (`sigen`) with a floor above the version the test reads."""
    monkeypatch.setattr(versions, "FLOORS", (VersionFloor("sigen", "9.0.0", blocks=blocks),))
    monkeypatch.setattr(BatteryControl, "_integration_version", lambda self, domain: "1.0.0" if domain else None)


async def test_a_flagged_release_is_told_carried_and_never_holds_back_the_control_or_the_test(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    _floors(monkeypatch, blocks=False)
    control = await _started(hass, site, controller)
    need = f"{NEED_UPDATE}:sigen:9.0.0"
    assert need in control.status()["needs"]
    assert not control.options().shadow_only and control.state() == "on"
    assert not (control.hardware_test_refusal() or "").endswith(need)
    flag = {"domain": "sigen", "version": "1.0.0", "minimum": "9.0.0", "blocks": False}
    assert control.snapshot()["integration_flag"] == flag
    assert battery_block(hass, control)["integration_flag"] == flag
    await control.async_stop()


async def test_a_release_that_breaks_the_control_keeps_it_shadow_only_and_refuses_the_test(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    _floors(monkeypatch, blocks=True)
    control = await _started(hass, site, controller)
    need = f"{NEED_TOO_OLD}:sigen:9.0.0"
    assert need in control.status()["needs"]
    assert control.options().shadow_only and control.state() == "shadow_only"
    assert control.hardware_test_refusal() == f"needs:{need}"
    with pytest.raises(TrialRefused) as refused:
        await control.async_trial("hold", None, 5, force=True)
    assert refused.value.code == need
    # Reading goes on: the battery's level and power are still the plant's.
    assert control.facts.soc_pct is not None
    # Updated: control is back.
    monkeypatch.setattr(BatteryControl, "_integration_version", lambda self, domain: "9.0.0" if domain else None)
    assert not control.options().shadow_only and not any(n.startswith(NEED_TOO_OLD) for n in control._needs())
    await control.async_stop()


def test_huawei_solar_2_2_0_to_2_3_3_holds_control_back_and_older_and_fixed_releases_do_not() -> None:
    # 2.2.0..2.3.3: on some firmwares the whole config read fails (register 47842) and the maximum charging and
    # discharging power numbers, which a hold and its hand-back write, go unavailable (wlcrs/huawei_solar#1495).
    for version in ("2.2.0", "2.3.0", "2.3.3", "2.3.4b1"):
        flag = version_flag("huawei_solar", version)
        assert flag is not None and flag.blocks and flag.need == f"{NEED_TOO_OLD}:huawei_solar:2.3.4", version
    for version in ("2.1.9", "2.3.4", "2.4.0"):
        assert version_flag("huawei_solar", version) is None, version


def test_solis_modbus_before_4_6_0_blocks_control_for_the_battery_power_nets_sign() -> None:
    # Solis is field-tested without a hardware test on each plant (owner, 2026-12-02), so an older release, whose
    # Battery Power Net can read a discharge as a charge, holds control back (shadow only) until it is updated.
    flag = version_flag("solis_modbus", "4.5.0")
    assert flag is not None and flag.blocks and flag.need == f"{NEED_TOO_OLD}:solis_modbus:4.6.0"
    assert version_flag("solis_modbus", "4.6.0-rc.15") is not None
    assert version_flag("solis_modbus", "4.6.0") is None


def test_alphaess_modbus_before_1_17_1_blocks_control_as_the_field_tested_recipe_was_read_there() -> None:
    # Alpha ESS is field-tested without a hardware test on each plant (owner, 2026-12-22) on 1.17.1, whose Generic
    # Dispatch (duration, auto-off timer, the mode select's cache) the recipe relies on: an older release holds
    # control back (shadow only) until it is updated, and an unreadable version holds it too.
    from custom_components.spotnav.battery.integration_versions import unverifiable_flag

    for version in ("1.15.0", "1.17.0", "1.17.1b1"):
        flag = version_flag("alphaess_modbus", version)
        assert flag is not None and flag.blocks and flag.need == f"{NEED_TOO_OLD}:alphaess_modbus:1.17.1", version
    assert version_flag("alphaess_modbus", "1.17.1") is None and version_flag("alphaess_modbus", "1.18.0") is None
    assert unverifiable_flag("alphaess_modbus", None) is not None


def test_sigen_before_2_0_4_is_flagged_for_its_lost_writes_and_control_goes_on() -> None:
    # 2.0.4: a write timeout recycles a dead link and queued commands expire after 10 s; before it, writes after a
    # router restart timed out silently for about ten minutes (TypQxQ/Sigenergy-Local-Modbus#526). Every write is
    # read back, so control goes on.
    for version in ("1.2.7.5", "2.0.3", "2.0.4b2"):
        flag = version_flag("sigen", version)
        assert flag is not None and not flag.blocks and flag.need == f"{NEED_UPDATE}:sigen:2.0.4", version
    assert version_flag("sigen", "2.0.4") is None and version_flag("sigen", "2.1.0") is None



def test_a_blocking_floor_cannot_be_checked_without_a_readable_version() -> None:
    from custom_components.spotnav.battery.integration_versions import unverifiable_flag

    for version in (None, "", "main", "dev"):
        flag = unverifiable_flag("solis_modbus", version)
        assert flag is not None and flag.blocks and flag.need == f"{NEED_TOO_OLD}:solis_modbus:4.6.0"
    assert unverifiable_flag("solis_modbus", "4.6.0") is None
    assert unverifiable_flag("solis_modbus", "4.5.0") is None  # parses: `version_flag` blocks it
    # No blocking floor for the domain: nothing to hold.
    assert unverifiable_flag("sigen", None) is None
    assert unverifiable_flag(None, None) is None


async def test_a_field_tested_recipe_whose_blocking_floor_cannot_be_checked_stays_shadow_only(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    monkeypatch.setattr(versions, "FLOORS", (VersionFloor("sigen", "9.0.0", blocks=True),))
    monkeypatch.setattr(BatteryControl, "_integration_version", lambda self, domain: "main" if domain else None)
    control = await _started(hass, site, controller)
    assert f"{NEED_TOO_OLD}:sigen:9.0.0" in control.status()["needs"]
    assert control.options().shadow_only and control.state() == "shadow_only"
    # A release that parses and meets the floor: control is back.
    monkeypatch.setattr(BatteryControl, "_integration_version", lambda self, domain: "9.0.0" if domain else None)
    assert not control.options().shadow_only
    await control.async_stop()
