"""The battery integrations' known bad releases (`battery/integration_versions.py`): a version in a bad range is
named in the checklist with the release to update to, carried in the diagnostics and the tester's report, and where
it breaks the control's own entities control waits as shadow only; reading goes on, and a version that cannot be
read flags nothing. A setting in the integration's own options that breaks the control (EcoFlow's Battery Hold and
Poll Interval) holds it back the same way, named with the value to set."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.battery import integration_versions as versions
from custom_components.spotnav.battery.control import BatteryControl, TrialRefused
from custom_components.spotnav.battery.integration_versions import (
    ECOFLOW_DOMAIN,
    NEED_SETTING,
    NEED_TOO_OLD,
    NEED_UPDATE,
    VersionFloor,
    below,
    parse,
    setting_flags,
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


def test_ef_powerocean_before_2_14_4_blocks_control_as_the_field_tested_recipe_was_read_there() -> None:
    # EcoFlow is field-tested without a hardware test on each plant (owner, 2026-12-29) on 2.14.4: an older release
    # holds control back (shadow only) until it is updated, and an unreadable version holds it too.
    from custom_components.spotnav.battery.integration_versions import unverifiable_flag

    for version in ("2.14.2", "2.14.3", "2.14.4b1"):
        flag = version_flag("ef_powerocean_tcpmodbus", version)
        assert flag is not None and flag.blocks and flag.need == f"{NEED_TOO_OLD}:ef_powerocean_tcpmodbus:2.14.4", version
    assert version_flag("ef_powerocean_tcpmodbus", "2.14.4") is None
    assert version_flag("ef_powerocean_tcpmodbus", "2.15.0") is None
    assert unverifiable_flag("ef_powerocean_tcpmodbus", None) is not None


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


# ---- the integration's own settings (`setting_flags`) ----------------------------------------------------------------


def test_ecoflow_settings_block_unless_the_hold_is_emulated_and_the_poll_is_10_s_or_less() -> None:
    def needs(options: dict[str, Any], data: dict[str, Any] | None = None) -> list[str]:
        return [flag.need for flag in setting_flags("ecoflow", ECOFLOW_DOMAIN, data or {}, options)]

    hold, scan = f"{NEED_SETTING}:{ECOFLOW_DOMAIN}:battery_hold", f"{NEED_SETTING}:{ECOFLOW_DOMAIN}:scan_interval"
    assert needs({"battery_hold": "emulated", "scan_interval": 5}) == []
    assert needs({"battery_hold": "emulated", "scan_interval": 10}) == []
    # None stored: the integration's defaults, native (2.14.2) and 5 s.
    assert needs({}) == [hold]
    assert needs({"battery_hold": "native"}) == [hold]
    assert needs({"battery_hold": "something new", "scan_interval": 5}) == [hold]
    assert needs({"battery_hold": "emulated", "scan_interval": 30}) == [scan]
    assert needs({"battery_hold": "emulated", "scan_interval": "fast"}) == [scan]
    assert needs({"battery_hold": "native", "scan_interval": 11}) == [hold, scan]
    # The options win over what the setup stored.
    assert needs({"battery_hold": "emulated"}, {"battery_hold": "native", "scan_interval": 30}) == [scan]
    flag = setting_flags("ecoflow", ECOFLOW_DOMAIN, {}, {})[0]
    assert flag.blocks and flag.as_dict() == {
        "domain": ECOFLOW_DOMAIN, "setting": "battery_hold", "value": "native", "blocks": True,
    }
    # Another brand, or the brand on another integration, is never read.
    assert setting_flags("sigenergy", ECOFLOW_DOMAIN, {}, {}) == ()
    assert setting_flags("ecoflow", "ecoflow_energy", {}, {}) == ()
    assert setting_flags("sigenergy", "sigen", {}, {"battery_hold": "native", "scan_interval": 30}) == ()


async def _ecoflow(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer: Any, hass_storage: dict[str, Any]
) -> tuple[Any, BatteryControl]:
    """The EcoFlow plant of the golden traces, its control running (the settings it needs)."""
    from tests.test_battery_control_golden_brands import World  # noqa: PLC0415 - its fixtures need a test

    world = await World(hass, monkeypatch, freezer, "ecoflow").build(hass_storage)
    return world, await world.running()


def _configure(hass: HomeAssistant, world: Any, **options: Any) -> None:
    """The person's choice in EF-PowerOcean-TcpModbus → Configure."""
    hass.config_entries.async_update_entry(world.plant.owner, options=options)


@pytest.mark.parametrize(
    "options, setting, version",
    [({"battery_hold": "native", "scan_interval": 5}, "battery_hold", "2.14.4"),
     ({"scan_interval": 5}, "battery_hold", "2.14.4"),
     ({"battery_hold": "native", "scan_interval": 30}, "battery_hold", "2.14.4"),
     ({"battery_hold": "emulated", "scan_interval": 30}, "scan_interval", "2.14.2")],
)
async def test_an_ecoflow_setting_that_breaks_the_control_keeps_it_shadow_only_and_refuses_the_test(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer: Any, hass_storage: dict[str, Any],
    options: dict[str, Any], setting: str, version: str,
) -> None:
    world, control = await _ecoflow(hass, monkeypatch, freezer, hass_storage)
    assert control.integration_setting_flags() == ()
    # The release the setting matters on (the Poll Interval up to 2.14.2 only).
    world.version = version
    _configure(hass, world, **options)
    need = f"{NEED_SETTING}:{ECOFLOW_DOMAIN}:{setting}"
    assert need in control.status()["needs"]
    assert control.options().shadow_only and control.state() == "shadow_only"
    # On 2.14.2 the release's own floor refuses first (`integration_versions.FLOORS`); the setting still shows.
    first = f"{NEED_TOO_OLD}:{ECOFLOW_DOMAIN}:2.14.4" if version == "2.14.2" else need
    assert control.hardware_test_refusal() == f"needs:{first}"
    assert await control.async_hardware_test_start() == f"needs:{first}"
    with pytest.raises(TrialRefused) as refused:
        await control.async_trial("hold", None, 5, force=True)
    assert refused.value.code == first
    flags = control.snapshot()["integration_settings"]
    assert [flag["setting"] for flag in flags] == [setting] and flags[0]["blocks"] is True
    assert battery_block(hass, control)["integration_settings"] == flags
    # Reading goes on.
    assert control.facts.soc_pct is not None
    # Changed as asked: control is back, where the release is no older than the field-tested recipe's floor.
    _configure(hass, world, battery_hold="emulated", scan_interval=5)
    assert not any(n.startswith(NEED_SETTING) for n in control._needs())
    if version == "2.14.2":
        assert control._needs() == [f"{NEED_TOO_OLD}:{ECOFLOW_DOMAIN}:2.14.4"] and control.state() == "shadow_only"
        world.version = "2.14.4"
    assert not control.options().shadow_only and control.state() == "on"
    await control.async_stop()


async def test_a_setting_check_never_reads_or_blocks_another_brand(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    # The owner's Sigenergy plant's entry with values that would block an EcoFlow plant.
    owner = hass.config_entries.async_get_entry("ENTRY")
    assert owner is not None
    hass.config_entries.async_update_entry(owner, options={"battery_hold": "native", "scan_interval": 30})
    control = await _started(hass, site, controller)
    assert control.integration_setting_flags() == ()
    assert not any(need.startswith(NEED_SETTING) for need in control.status()["needs"])
    assert not control.options().shadow_only
    assert battery_block(hass, control)["integration_settings"] == []
    await control.async_stop()


# ---- EcoFlow 2.14.3: Battery Hold by model, Poll Interval free -------------------------------------------------------


def _ef_needs(options: dict[str, Any], *, minor: int | None, version: str | None) -> list[str]:
    return [
        flag.setting
        for flag in setting_flags("ecoflow", ECOFLOW_DOMAIN, {}, options, minor_version=minor, version=version)
    ]


@pytest.mark.parametrize(
    "options, needs",
    [
        ({}, []),  # no model stored: the three-phase PowerOcean, emulated
        ({"inverter_model": "powerocean_three_phase"}, []),
        ({"inverter_model": "powerocean_single_phase"}, []),
        ({"inverter_model": "ocean_2"}, []),
        ({"inverter_model": "powerocean_plus"}, ["battery_hold"]),  # native by default
        ({"inverter_model": "powerocean_9000"}, ["battery_hold"]),  # unknown: fail closed
        ({"inverter_model": "powerocean_three_phase", "battery_hold": "native"}, ["battery_hold"]),
        ({"inverter_model": "powerocean_plus", "battery_hold": "emulated"}, []),
        ({"battery_hold": "something new"}, ["battery_hold"]),
    ],
)
def test_ecoflow_2_14_3_reads_a_missing_battery_hold_as_the_models_default(
    options: dict[str, Any], needs: list[str]
) -> None:
    for version in (
        "2.14.3", "2.14.3b1", "2.14.3b2", "2.14.3-beta.1", "2.14.4", "2.14.4-beta.1", "2.14.10", "2.15.0b1", "2.15.0-beta.2",
        "2.15.0", "2.15.3",
    ):
        assert _ef_needs(options, minor=3, version=version) == needs


@pytest.mark.parametrize("version", ["2.16.0", "2.16.0b1", "2.16", "3.0.0", "2.14.2", None, "main"])
def test_the_models_battery_hold_defaults_hold_only_on_the_releases_they_were_tested_on(version: str | None) -> None:
    # A later release may change a model's default, an older one has none: a missing Battery Hold is native there,
    # an emulated one stored still runs.
    assert _ef_needs({"inverter_model": "powerocean_three_phase"}, minor=3, version=version) == ["battery_hold"]
    assert _ef_needs({}, minor=3, version=version) == ["battery_hold"]
    assert "battery_hold" not in _ef_needs({"battery_hold": "emulated"}, minor=3, version=version)


def test_the_tested_range_counts_a_pre_release_as_its_release() -> None:
    trusted = versions.ecoflow_model_defaults_trusted
    assert trusted("2.14.3") and trusted("2.14.3b2") and trusted("2.14.4-beta.1") and trusted("2.14.99")
    assert trusted("2.15.0") and trusted("2.15.0b1") and trusted("2.15.0-beta.2")
    assert not trusted("2.14.2") and not trusted("2.16.0") and not trusted("2.16.0b1") and not trusted("2.16")
    assert not trusted(None) and not trusted("") and not trusted("dev")


def test_the_expiring_command_action_is_used_only_on_the_releases_it_was_read_on() -> None:
    # `set_battery_command` with `expire_in` came in 2.7.0 (its first two betas named the field `timeout`) and was
    # read up to 2.15.0-beta.3: everything else, and a version that cannot be read, keeps the entity path.
    gate = versions.ecoflow_expire_service
    for version in ("2.7.0", "2.7.1", "2.12.0", "2.14.3", "2.14.3b2", "2.14.4-beta.1", "2.15.0-beta.3", "2.15.9"):
        assert gate(version), version
    for version in ("2.6.0", "2.7.0b1", "2.7.0-beta.2", "2.7.0-beta.3", "2.16.0", "2.16.0b1", "3.0.0", None, "", "main"):
        assert not gate(version), version
    assert versions.ECOFLOW_EXPIRED_EVENT == "ef_powerocean_tcpmodbus_command_expired"
    assert (versions.ECOFLOW_EXPIRE_MIN_S, versions.ECOFLOW_EXPIRE_MAX_S) == (60, 86_400)


def test_from_minor_version_2_settings_are_read_from_the_options_only() -> None:
    # The integration copied its settings to the options at minor version 2 and reads the options only: a stale
    # Native left in what the setup stored is not what it runs on, and never blocks for ever.
    def needs(data: dict[str, Any], options: dict[str, Any], minor: int | None, version: str | None) -> list[str]:
        return [
            flag.setting
            for flag in setting_flags("ecoflow", ECOFLOW_DOMAIN, data, options, minor_version=minor, version=version)
        ]

    stale = {"battery_hold": "native", "scan_interval": 30, "inverter_model": "powerocean_plus"}
    assert needs(stale, {"battery_hold": "emulated"}, 2, "2.14.2") == []
    assert needs(stale, {"battery_hold": "emulated"}, 3, "2.14.3") == []
    # Nothing in the options: the integration's own defaults, not the stale data (2.14.3: the three-phase default).
    assert needs(stale, {}, 3, "2.14.3") == []
    assert needs(stale, {}, 2, "2.14.2") == ["battery_hold"]
    # Before minor version 2, or where it cannot be read: as before, the options, else what the setup stored.
    assert needs(stale, {"battery_hold": "emulated"}, 1, "2.14.2") == ["scan_interval"]
    assert needs(stale, {}, 1, "2.14.2") == ["battery_hold", "scan_interval"]
    assert needs(stale, {"battery_hold": "emulated"}, None, "2.14.2") == ["scan_interval"]
    assert needs({"battery_hold": "emulated"}, {}, None, None) == []


def test_ecoflow_before_2_14_3_or_unreadable_reads_a_missing_battery_hold_as_native() -> None:
    three_phase = {"inverter_model": "powerocean_three_phase"}
    # An entry from 2.14.2 or older (minor version below 3).
    assert _ef_needs(three_phase, minor=2, version="2.14.3") == ["battery_hold"]
    assert _ef_needs(three_phase, minor=1, version="2.14.2") == ["battery_hold"]
    # The entry's minor version not read.
    assert _ef_needs(three_phase, minor=None, version="2.14.3") == ["battery_hold"]
    # The loaded release older than 2.14.3 (a downgrade keeps the entry's minor version) or not read.
    assert _ef_needs(three_phase, minor=3, version="2.14.2") == ["battery_hold"]
    assert _ef_needs(three_phase, minor=3, version=None) == ["battery_hold"]
    assert _ef_needs(three_phase, minor=3, version="dev") == ["battery_hold"]
    # A stored Emulated always wins.
    assert _ef_needs({"battery_hold": "emulated"}, minor=None, version=None) == []


def test_ecoflow_poll_interval_is_checked_only_up_to_2_14_2() -> None:
    slow = {"battery_hold": "emulated", "scan_interval": 30}
    assert _ef_needs(slow, minor=1, version="2.14.2") == ["scan_interval"]
    assert _ef_needs(slow, minor=3, version="2.14.2") == ["scan_interval"]
    assert _ef_needs(slow, minor=3, version="2.14.3") == []
    assert _ef_needs(slow, minor=3, version="2.14.3b1") == []
    assert _ef_needs(slow, minor=3, version="2.14.3-beta.1") == []
    # Not read: checked as before (fail closed).
    assert _ef_needs(slow, minor=3, version=None) == ["scan_interval"]
    assert _ef_needs(slow, minor=3, version="main") == ["scan_interval"]


def test_from_release_counts_a_pre_release_as_the_release() -> None:
    assert versions.from_release("2.14.3b1", "2.14.3") is True
    assert versions.from_release("2.14.3", "2.14.3") is True
    assert versions.from_release("2.14.2", "2.14.3") is False
    assert versions.from_release("2.14.10", "2.14.3") is True
    assert versions.from_release(None, "2.14.3") is None
    assert versions.from_release("dev", "2.14.3") is None


async def test_an_ecoflow_2_14_3_plant_on_its_defaults_with_a_slow_poll_is_controlled(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer: Any, hass_storage: dict[str, Any]
) -> None:
    """The plant as 2.14.3's migration leaves it: minor version 3, the default Emulated dropped, a 30 s poll."""
    world, control = await _ecoflow(hass, monkeypatch, freezer, hass_storage)
    owner = world.plant.owner
    hass.config_entries.async_update_entry(
        owner, minor_version=3, options={"inverter_model": "powerocean_three_phase", "scan_interval": 30}
    )
    # The release not read: held back as on 2.14.2.
    monkeypatch.setattr(BatteryControl, "_integration_version", lambda self, domain: None)
    assert [flag.setting for flag in control.integration_setting_flags()] == ["battery_hold", "scan_interval"]
    assert control.options().shadow_only
    monkeypatch.setattr(BatteryControl, "_integration_version", lambda self, domain: "2.14.2")
    assert [flag.setting for flag in control.integration_setting_flags()] == ["battery_hold", "scan_interval"]
    monkeypatch.setattr(
        BatteryControl, "_integration_version", lambda self, domain: "2.14.3b1" if domain == ECOFLOW_DOMAIN else None
    )
    assert control.integration_setting_flags() == ()
    # Below the field-tested recipe's floor (2.14.4) control still waits; on it, it runs.
    assert control.state() == "shadow_only"
    monkeypatch.setattr(
        BatteryControl, "_integration_version", lambda self, domain: "2.14.4" if domain == ECOFLOW_DOMAIN else None
    )
    assert control.integration_setting_flags() == ()
    assert not control.options().shadow_only and control.state() == "on"
    # On a PowerOcean Plus the default is Native: held back.
    hass.config_entries.async_update_entry(owner, options={"inverter_model": "powerocean_plus", "scan_interval": 30})
    assert [flag.setting for flag in control.integration_setting_flags()] == ["battery_hold"]
    assert control.options().shadow_only
    await control.async_stop()
