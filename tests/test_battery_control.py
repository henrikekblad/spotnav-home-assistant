"""The battery write path's shell on a site, against a fake Sigenergy plant whose entity services behave as the
integration's (read back on the next poll, dropped in read-only mode, raising), behind the site's gate
(`battery/gate.py`): shadow only by default, the opt-in, a passed verification for the plant's firmware."""

from __future__ import annotations

import math

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav.battery import commands as commands_module, control as control_module, gate
from custom_components.spotnav.battery import export_shell as export_shell_module
from custom_components.spotnav.battery.control import BatteryControl, ControlNotReachable, TrialRefused, store_key
from custom_components.spotnav.battery.verify import TEST_CHARGE_KW
from custom_components.spotnav.const import CONF_MAIN_FUSE_A
from custom_components.spotnav.runtime import site_controller_for
from custom_components.spotnav.site.site_capacity_controller import SiteCapacityController
from tests import battery_patch
from tests.world import setup_charger_and_site

pytestmark = pytest.mark.usefixtures("offline_relay")

PACKAGE = Path(__file__).parent.parent / "custom_components" / "spotnav"
SIGEN = json.loads((Path(__file__).parent / "fixtures" / "battery" / "brands.json").read_text(encoding="utf-8"))["sigenergy"]
SWITCH = "switch.sigen_plant_remote_ems_controlled_by_home_assistant"
MODE = "select.sigen_plant_remote_ems_control_mode"
DISCHARGE = "number.sigen_plant_ess_max_discharging_limit"
CHARGE = "number.sigen_plant_ess_max_charging_limit"
WORK_MODE = "sensor.sigen_plant_ems_work_mode"
FIRMWARE = "sensor.sigen_inverter_firmware_version"
CONTROLS = {SWITCH: "off", MODE: "unavailable", DISCHARGE: "23.04", WORK_MODE: "max_self_consumption"}
#: The site's own reading of a charger's last current (`_site` replaces it with no car).
_CHARGER_ALLOWED_A = SiteCapacityController.charger_allowed_a
#: The house's own load in the fake (kW): the battery covers it when it may.
HOUSE_KW = 2.0
def _plant(hass: HomeAssistant) -> str:
    """The owner's plant (`brands.json`) with its Remote EMS controls enabled and its charge limit never set."""
    owner = MockConfigEntry(domain="sigen", entry_id="ENTRY")
    owner.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=owner.entry_id, identifiers={("sigen", "plant")}, name="Sigen Plant", manufacturer="Sigenergy"
    )
    registry = er.async_get(hass)
    rows = [*SIGEN["entities"], {
        "entity_id": CHARGE, "unique_id": "ENTRY_sigen_plant_plant_ess_max_charging_limit", "state": "unknown",
        "unit": "kW", "disabled": False,
    }]
    for row in rows:
        domain, object_id = row["entity_id"].split(".", 1)
        control = row["entity_id"] in CONTROLS or row["entity_id"] == CHARGE
        if row["disabled"] and not control:
            continue
        entry = registry.async_get_or_create(
            domain, "sigen", row["unique_id"], device_id=device.id, config_entry=owner, suggested_object_id=object_id
        )
        assert entry.entity_id == row["entity_id"]
        state = CONTROLS.get(row["entity_id"], row["state"])
        attributes: dict[str, Any] = {"unit_of_measurement": row["unit"]} if row.get("unit") else {}
        if domain == "number":
            attributes["step"] = 0.001
        hass.states.async_set(entry.entity_id, state, attributes)
    return SIGEN["battery"]


class Plant:
    """The integration's entity services: a write reads back at once, unless the plant is read-only."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.read_only = False
        self.raises = False
        #: The integration never answers (a Modbus or cloud call that hangs): the call waits until cancelled.
        self.hangs = False
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.stored_at_first_call: Any = None
        for domain, service in (("number", "set_value"), ("select", "select_option"), ("switch", "turn_on"),
                                ("switch", "turn_off")):
            hass.services.async_register(domain, service, self._handler(domain, service))

    def _set(self, entity_id: str, state: str) -> None:
        old = self.hass.states.get(entity_id)
        self.hass.states.async_set(entity_id, state, None if old is None else dict(old.attributes))

    def _handler(self, domain: str, service: str):
        async def handle(call: ServiceCall) -> None:
            if not self.calls:
                self.stored_at_first_call = self.storage.get(store_key(self.entry_id), {}).get("data")
            self.calls.append((domain, service, dict(call.data)))
            if self.hangs:
                await asyncio.Event().wait()
            if isinstance(self.raises, Exception):
                raise self.raises
            if self.raises:
                raise HomeAssistantError("Modbus write failed")
            if self.read_only:
                return  # the integration logs an error and returns
            entity_id = call.data["entity_id"]
            entity_id = entity_id[0] if isinstance(entity_id, list) else entity_id
            if domain == "number":
                self._set(entity_id, f"{float(call.data['value']):g}")
            elif domain == "select":
                self._set(entity_id, call.data["option"])
            else:
                on = service == "turn_on"
                self._set(entity_id, "on" if on else "off")
                self._set(MODE, "PCS Remote Control" if on else "unavailable")
                self._set(WORK_MODE, "remote_ems" if on else "max_self_consumption")

        return handle


    def power_kw(self) -> float:
        """The battery's power as the plant runs it now (kW, + charging): it covers the house in Maximum Self
        Consumption, stops under a hold (discharge limit 0), charges at its limit in Command Charging (no sun: the
        hold, PV First at a charge limit of 0, charges nothing)."""
        if not self.obeys:
            return -HOUSE_KW
        state = self.hass.states.get
        if state(SWITCH).state == "on" and state(MODE).state in (
            "Command Charging (Grid First)", "Command Charging (PV First)"
        ):
            return float(state(CHARGE).state)
        if state(DISCHARGE).state == "0":
            return 0.0
        return -HOUSE_KW


async def _site(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], *, own: bool = False,
    **site_kwargs: Any,
):
    """A site with the owner's plant. Its own battery control is shut down unless `own` (a test makes its own)."""
    battery = _plant(hass)
    _charger, site = await setup_charger_and_site(hass, battery_aggregate_power_entity=battery, **site_kwargs)
    controller = site_controller_for(hass, site.entry_id)
    assert controller is not None
    plant = Plant(hass)
    plant.obeys = True  # type: ignore[attr-defined]
    plant.storage = hass_storage  # type: ignore[attr-defined]
    plant.entry_id = site.entry_id  # type: ignore[attr-defined]
    monkeypatch.setattr(BatteryControl, "_battery_power", lambda self: (plant.power_kw(), 5.0))
    monkeypatch.setattr(BatteryControl, "_grid_import_kw", lambda self: HOUSE_KW + plant.power_kw())
    original = BatteryControl.inputs

    def inputs(self, now, control, **kwargs):
        return replace(original(self, now, control, **kwargs), headroom_a=20.0, measurement_ok=True)

    monkeypatch.setattr(BatteryControl, "inputs", inputs)
    # No car at the site's charger: its last current is 0 A (the HA-down grid charge cap counts it).
    monkeypatch.setattr(type(controller), "charger_allowed_a", lambda self, charger: 0.0)
    # No phase exports (the export side's fuse rule counts the sun's export).
    monkeypatch.setattr(BatteryControl, "_phase_export_a", lambda self, volts: [0.0, 0.0, 0.0])
    export_original = BatteryControl.export_inputs

    def export_inputs(self, now, control, **kwargs):
        return replace(export_original(self, now, control, **kwargs), measurement_ok=True)

    monkeypatch.setattr(BatteryControl, "export_inputs", export_inputs)
    # A beta tester's site for the export limit (its recipes are untested); a test of the gate sets its own.
    monkeypatch.setattr(export_shell_module, "learning_gate_open", lambda _hass, _site: True)
    if not own:
        await controller.battery_control.async_shutdown()
    return site, controller, plant


def _options(hass: HomeAssistant, site: MockConfigEntry, **flags: bool) -> None:
    hass.config_entries.async_update_entry(
        site, data={**site.data, **{f"battery_control_{key}": value for key, value in flags.items()}}
    )


def _accept_ha_down(hass: HomeAssistant, site: MockConfigEntry, accept: bool = True) -> None:
    """The site's acceptance of the HA-down risk, given for its setup now (the main fuse, the owner's Sigenergy)."""
    setup = gate.ha_down_setup(site.data.get(CONF_MAIN_FUSE_A), "sigenergy")
    hass.config_entries.async_update_entry(
        site, data={**site.data, gate.CONF_ACCEPT_HA_DOWN: accept, gate.CONF_ACCEPT_HA_DOWN_SETUP: setup}
    )


def _mode(hass: HomeAssistant, site: MockConfigEntry, mode: str) -> None:
    hass.config_entries.async_update_entry(site, data={**site.data, gate.CONF_MODE: mode})


def _passed(control: BatteryControl, **outcomes: str) -> None:
    """A passed verification report for the plant's firmware as the control reads it now."""
    control.facts = control._read_facts()
    key = control.firmware_key()
    modes = {"hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"} | outcomes
    control.reports[key] = gate.merge_report(
        None, {"brand": "sigenergy", "started_at": dt_util.now().isoformat(),
               "modes": {mode: {"mode": mode, "outcome": outcome} for mode, outcome in modes.items()}},
        key=key, attempts=1, now=dt_util.now(),
    )


def _on(hass: HomeAssistant, site: MockConfigEntry, control: BatteryControl, **flags: bool) -> None:
    """Control on: opted in, shadow only off, the verification passed."""
    _options(hass, site, enabled=True, shadow_only=False, **flags)
    control._enabled_seen = True
    _passed(control)


def _forget_firmware_key(hass_storage: dict[str, Any], site: MockConfigEntry) -> None:
    """The plant's firmware never read: the key the site's first (shut down) control kept is dropped from the store.
    A field-tested recipe's first control now reads and keeps it before the test removes the sensor."""
    gate_data = hass_storage.get(store_key(site.entry_id), {}).get("data", {}).get("gate")
    if isinstance(gate_data, dict):
        gate_data["key"] = None


async def _started(hass, site, controller, plan_source=None, **kwargs) -> BatteryControl:
    control = BatteryControl(hass, controller, plan_source=plan_source, **kwargs)
    await control.async_start()
    _on(hass, site, control)
    return control


def _hold(_now):
    return ("hold", 0.0, None)


# --- the gate ------------------------------------------------------------------------------------------------------


async def test_shadow_only_is_the_default_and_refuses_every_write_while_it_logs_what_it_would_do(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    _export_limit(hass)
    control = BatteryControl(hass, controller, plan_source=_hold, sell_source=lambda _now: -12.0)
    await control.async_start()
    # Opted in with shadow only stored on (a field-tested Sigenergy plant leaves it off by default; a site that
    # stored it keeps it).
    _options(hass, site, enabled=True, shadow_only=True)
    _passed(control)
    assert control.state() == "shadow_only"
    now = dt_util.now()
    for index in range(6):
        await control.async_look(now + timedelta(seconds=10 * index))
    assert plant.calls == []
    would = [row for row in control.log if row["kind"] == "would_do"]
    assert len(would) == 1 and would[0]["reason"] == "hold" and would[0]["blocker"] is None
    assert [write["role"] for write in would[0]["writes"]] == ["charge_limit", "remote_ems", "control_mode"]
    with pytest.raises(ControlNotReachable):
        await control.async_tick()
    with pytest.raises(ControlNotReachable):
        await control.async_verify_step()
    with pytest.raises(ControlNotReachable):
        await control.async_export_tick()
    with pytest.raises(TrialRefused) as refused:
        await control.async_trial("hold", None, 5, force=False)
    assert refused.value.code == "shadow_only"
    await control.async_stop()
    assert plant.calls == []
    assert hass.states.get(DISCHARGE).state == "23.04" and hass.states.get(EXPORT).state == "11.5"


async def test_nothing_is_done_while_the_opt_in_is_off(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller, plan_source=_hold)
    await control.async_start()
    _options(hass, site, shadow_only=False)
    _passed(control)
    for index in range(4):
        await control.async_look(dt_util.now() + timedelta(seconds=10 * index))
    assert control.state() == "off" and plant.calls == []
    assert not any(row["kind"] in ("enter", "write", "would_do", "verify_started") for row in control.log)


async def test_enabling_without_a_passed_verification_runs_no_plan_action(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=False)
    with pytest.raises(ControlNotReachable):
        await control.async_tick()
    # A car charging makes the moment unsuitable: the routine waits, and nothing of the plan is written.
    monkeypatch.setattr(type(controller.battery_shadow), "grid_charging", lambda self: (("entry_a",), 7.0))
    for index in range(4):
        await control.async_look(dt_util.now() + timedelta(seconds=10 * index))
    assert plant.calls == []
    assert control.state() == "waiting" and control.status()["line"] == "waiting:car_charging"


# --- the writes ----------------------------------------------------------------------------------------------------


async def test_a_hold_is_written_in_order_read_back_with_the_snapshot_stored_first_and_restored_after_a_restart(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    now = dt_util.now()
    for index in range(6):
        await control.async_tick(now + timedelta(seconds=10 * index))
    assert [(domain, service) for domain, service, _data in plant.calls] == [
        ("number", "set_value"), ("switch", "turn_on"), ("select", "select_option")
    ]
    assert plant.calls[0][2] == {"entity_id": CHARGE, "value": 0.0}
    assert plant.calls[2][2]["option"] == "Command Charging (PV First)"
    # The snapshot was on disk before the first write.
    assert plant.stored_at_first_call["state"]["snapshot"] == {"charge_limit": "unknown", "discharge_limit": "23.04"}
    assert control.executor.state.phase == "active"
    assert control.snapshot()["executor"]["state"]["action"] == "hold"
    # Sigenergy's grid charge has no expiry of its own: nothing lifts, nothing bounds it (diagnostics only).
    expiry = control.snapshot()["expiry"]
    assert expiry["balanced"]["kind"] == "none" and expiry["per_phase"]["kind"] == "none"
    assert not expiry["balanced"]["lifts"] and expiry["balanced"]["ha_down_energy_kwh"] is None
    assert "expiry" not in control.status()
    # Nothing for the routine's mode `expiry` to try on Sigenergy: a run never lists it.
    assert control._expiry_to_test() is None and not control._expiry_due(control.report())

    # HA stops without handing back; the next start restores before anything else.
    again = BatteryControl(hass, controller, plan_source=_hold)
    plant.calls.clear()
    await again.async_start()
    # The mode first: the battery covers a peak again before Remote EMS goes off; the charge limit's "never set" is
    # restored as the rating.
    assert [(domain, service) for domain, service, _data in plant.calls] == [
        ("select", "select_option"), ("switch", "turn_off"), ("number", "set_value")
    ]
    assert hass.states.get(SWITCH).state == "off"
    assert hass.states.get(CHARGE).state == "20.6"
    assert hass.states.get(DISCHARGE).state == "23.04", "a limit it never wrote is left as found"
    assert again.executor.state.phase == "idle"
    assert again.log[0]["reason"] == "restart"
    assert site.entry_id


async def test_a_restart_waits_for_a_late_integration_before_it_restores(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    now = dt_util.now()
    for index in range(6):
        await control.async_tick(now + timedelta(seconds=10 * index))
    assert control.executor.state.phase == "active"
    # HA restarts; the plant's integration loads late: its switch is the registry's restored placeholder and its
    # services are not there yet.
    hass.states.async_set(SWITCH, "unavailable", {"restored": True})
    hass.services.async_remove("switch", "turn_off")

    def loaded() -> None:
        hass.services.async_register("switch", "turn_off", plant._handler("switch", "turn_off"))
        hass.states.async_set(SWITCH, "on", {})

    battery_patch.patch(monkeypatch, "STARTUP_LOOK_S", 0.01)
    hass.loop.call_later(0.1, loaded)
    plant.calls.clear()
    again = BatteryControl(hass, controller, plan_source=_hold)
    await again.async_start()
    assert [(domain, service) for domain, service, _data in plant.calls] == [
        ("select", "select_option"), ("switch", "turn_off"), ("number", "set_value")
    ]
    assert not any(row["kind"] in ("not_taken", "service_failed") for row in again.log)
    assert again.executor.state.phase == "idle" and hass.states.get(SWITCH).state == "off"


async def test_a_restart_waits_for_the_controls_only_so_long(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    now = dt_util.now()
    for index in range(6):
        await control.async_tick(now + timedelta(seconds=10 * index))
    hass.states.async_set(SWITCH, "unavailable", {"restored": True})
    battery_patch.patch(monkeypatch, "STARTUP_LOOK_S", 0.01)
    battery_patch.patch(monkeypatch, "STARTUP_WAIT_S", 0.05)
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 0.1)
    plant.calls.clear()
    again = BatteryControl(hass, controller, plan_source=_hold)
    await again.async_start()
    assert plant.calls, "after the wait the restore goes ahead with what is there"
    assert again.log[0]["reason"] == "restart"


async def test_a_stop_hands_the_battery_back_at_once(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    now = dt_util.now()
    for index in range(6):
        await control.async_tick(now + timedelta(seconds=10 * index))
    assert hass.states.get(MODE).state == "Command Charging (Grid First)"
    assert hass.states.get(CHARGE).state == "3"
    await control.async_stop()
    assert hass.states.get(SWITCH).state == "off"
    assert hass.states.get(CHARGE).state == "20.6", "a never-set limit comes back as the rating"
    assert control.executor.state.phase == "idle"


async def test_a_read_only_plant_drops_the_write_and_the_control_blocks_without_writing_again(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    plant.read_only = True
    control = await _started(hass, site, controller, plan_source=_hold)
    now = dt_util.now()
    for index in range(12):
        await control.async_tick(now + timedelta(seconds=10 * index))
    # The hold's write once, never again; its hand-back writes the limit's "never set" back as the rating (a write
    # sent may have landed), and that restore is retried on its own backoff until it is given up and blocked.
    assert [data["value"] for _domain, _service, data in plant.calls] == [0.0, 20.6]
    assert control.executor.state.phase == "restoring"
    assert control.executor.state.blocked.startswith("write_not_taken:charge_limit")


async def test_a_write_that_raises_is_not_taken_and_handed_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    plant.raises = True
    control = await _started(hass, site, controller, plan_source=_hold)
    now = dt_util.now()
    for index in range(4):
        await control.async_tick(now + timedelta(seconds=10 * index))
    assert control.executor.state.blocked.startswith("write_not_taken:charge_limit:service_failed")
    assert any(row["kind"] == "service_failed" for row in control.log)
    assert [data["value"] for _domain, _service, data in plant.calls] == [0.0, 20.6], "the hold, then its hand-back"


async def test_a_write_that_never_answers_is_given_up_on_as_not_taken_and_the_look_ends(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    battery_patch.patch(monkeypatch, "CALL_TIMEOUT_S", 0.05)
    plant.hangs = True
    control = await _started(hass, site, controller, plan_source=_hold)
    now = dt_util.now()
    for index in range(4):
        async with asyncio.timeout(5):
            await control.async_look(now + timedelta(seconds=10 * index))
    assert not control._lock.locked()
    # Its own reason: the block clears by itself (`executor.CALL_TIMEOUT_BLOCK_S`), no reset needed.
    assert control.executor.state.blocked == "call_timeout:charge_limit"
    failed = [row for row in control.log if row["kind"] == "service_failed"]
    assert failed and "no answer" in failed[0]["error"]
    assert any(row["kind"] == "not_taken" and row["why"] == "call_timeout" for row in control.log)
    assert [data["value"] for _domain, _service, data in plant.calls] == [0.0, 20.6], "the hold, then its hand-back"
    assert control._failed_looks == 0, "a write given up on is a write not taken, not a failed look"


async def test_a_plant_that_stops_answering_while_held_is_handed_back_once_it_answers_again(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    battery_patch.patch(monkeypatch, "CALL_TIMEOUT_S", 0.05)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    now = await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active" and hass.states.get(CHARGE).state == "3"
    plant.hangs = True
    calls = len(plant.calls)
    # A plan change needs writes the plant never answers: each look still ends and frees the lock.
    control._plan_source = _hold
    for _ in range(4):
        async with asyncio.timeout(5):
            now = await _looks(control, now, 1)
        assert not control._lock.locked()
    assert len(plant.calls) > calls
    assert any(row["kind"] == "service_failed" for row in control.log)
    # A stop is not held by the hung writes; with the deadline short it leaves the rest stored.
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 0.1)
    async with asyncio.timeout(5):
        await control.async_update_options({gate.CONF_ENABLED: False})
    assert control.executor.state.holds_snapshot
    plant.hangs = False
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 30.0)
    await _looks(control, now, 6)
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(CHARGE).state == "20.6"
    assert not control.executor.state.holds_snapshot


def _plant_silent(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, plant: Plant):
    """Every entity of the plant `unavailable` and no battery reading, as when its Modbus link goes silent; Home
    Assistant skips a service on an unavailable entity. Returns the plant's answer coming back."""
    saved: dict[str, tuple[str, dict[str, Any]]] = {}
    for entry in er.async_entries_for_config_entry(er.async_get(hass), "ENTRY"):
        state = hass.states.get(entry.entity_id)
        if state is not None:
            saved[entry.entity_id] = (state.state, dict(state.attributes))
            hass.states.async_set(entry.entity_id, "unavailable", dict(state.attributes))
    monkeypatch.setattr(BatteryControl, "_battery_power", lambda self: (None, None))
    plant.read_only = True

    def back() -> None:
        plant.read_only = False
        for entity_id, (state, attributes) in saved.items():
            hass.states.async_set(entity_id, state, attributes)
        monkeypatch.setattr(BatteryControl, "_battery_power", lambda self: (plant.power_kw(), 5.0))

    return back


@pytest.mark.parametrize(("silent_s", "handed_back"), [(90, False), (240, True)])
async def test_a_plant_silent_for_a_minute_and_a_half_is_ridden_out_and_a_longer_silence_handed_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], silent_s: int,
    handed_back: bool,
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    now = await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active"
    calls, rows = len(plant.calls), len(list(control.log))
    back = _plant_silent(hass, monkeypatch, plant)
    now = await _looks(control, now, silent_s // 10)
    back()
    now = await _looks(control, now, 40)
    new = list(control.log)[rows:]
    hand_backs = [row["reason"] for row in new if row["kind"] == "hand_back"]
    assert control.executor.state.blocked is None and control.executor.state.phase == "active"
    assert hass.states.get(MODE).state == "Command Charging (Grid First)"
    if handed_back:
        assert hand_backs == ["stale_data"], "handed back once, never blocked, and taken again after the rearm"
    else:
        # (The charge seen to act is told once, `proved`: no change to the plant.)
        assert hand_backs == [] and len(plant.calls) == calls
        assert [row for row in new if row["kind"] != "proved"] == []


class ModbusIOException(Exception):
    """Not a Home Assistant error: what a Modbus library may raise through an integration's service."""


async def test_a_write_that_raises_any_error_is_not_taken_and_the_state_is_still_stored_and_stop_still_runs(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    now = dt_util.now()
    for index in range(2):
        await control.async_tick(now + timedelta(seconds=10 * index))
    assert control.executor.state.phase == "active"
    plant.raises = ModbusIOException("no response from the plant")
    for index in range(2, 4):
        await control.async_tick(now + timedelta(seconds=10 * index))
    assert any(row["kind"] == "service_failed" for row in control.log)
    stored = hass_storage[store_key(site.entry_id)]["data"]["state"]
    assert stored["snapshot"] == {"charge_limit": "unknown", "discharge_limit": "23.04"}
    assert stored["phase"] == control.executor.state.phase
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 0.1)
    await control.async_shutdown()  # never raises: the hand-back is stored for the next start
    assert hass_storage[store_key(site.entry_id)]["data"]["state"]["phase"] == "restoring"


async def test_a_plant_in_ai_mode_is_left_alone(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    hass.states.async_set(WORK_MODE, "ai_mode")
    control = await _started(hass, site, controller, plan_source=_hold)
    await control.async_tick()
    assert plant.calls == []
    assert control.log[-1]["reason"].startswith("self_managed")


async def test_the_verification_routine_starts_through_the_shell(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller)
    control.reports.clear()
    now = dt_util.now()
    for index in range(4):
        await control.async_verify_step(now + timedelta(seconds=10 * index))
    assert control.verification is not None and control.verification.firmware == "V100R001C21SPC117"
    assert control.verification.current.mode == "hold"
    assert [service for _domain, service, _data in plant.calls][:2] == ["set_value", "turn_on"]
    await control.async_stop()
    assert hass.states.get(SWITCH).state == "off"
    assert battery_patch.read("HAND_BACK_DEADLINE_S") > 0


# --- the export limit --------------------------------------------------------------------------------------------------

EXPORT = "number.sigen_plant_grid_export_limitation"


def _export_limit(hass: HomeAssistant, state: str = "11.5") -> None:
    """The plant's Grid Export Limitation as on the owner's registry, enabled."""
    owner = hass.config_entries.async_get_entry("ENTRY")
    device = dr.async_get(hass).async_get_or_create(config_entry_id="ENTRY", identifiers={("sigen", "plant")})
    entry = er.async_get(hass).async_get_or_create(
        "number", "sigen", "ENTRY_sigen_plant_plant_grid_point_maximum_export_limitation", device_id=device.id,
        config_entry=owner, suggested_object_id="sigen_plant_grid_export_limitation",
    )
    assert entry.entity_id == EXPORT
    hass.states.async_set(EXPORT, state, {"unit_of_measurement": "kW", "step": 0.001})


async def test_the_export_limit_is_zero_below_a_zero_sell_price_and_back_after_without_touching_the_battery(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    _export_limit(hass)
    sell = {"now": -12.0}
    control = await _started(hass, site, controller, plan_source=lambda _now: None, sell_source=lambda _now: sell["now"])
    now = dt_util.now()
    for index in range(4):
        await control.async_tick(now + timedelta(seconds=10 * index))
    assert plant.calls == [("number", "set_value", {"entity_id": EXPORT, "value": 0.0})]
    assert plant.stored_at_first_call["export"]["state"]["snapshot"] == {"export_limit": "11.5"}
    assert control.export_executor.state.phase == "active" and control.acting()
    assert control.snapshot()["export"]["state"]["action"] == "curtail_export"

    # HA stops without handing back; the next start restores the limit before anything else.
    again = BatteryControl(hass, controller, plan_source=lambda _now: None, sell_source=lambda _now: sell["now"])
    plant.calls.clear()
    await again.async_start()
    assert plant.calls == [("number", "set_value", {"entity_id": EXPORT, "value": 11.5})]
    assert hass.states.get(EXPORT).state == "11.5"

    # The price turns positive while curtailing: handed back to the value found.
    for index in range(4):
        await again.async_tick(now + timedelta(minutes=5, seconds=10 * index))
    plant.calls.clear()
    sell["now"] = 3.0
    for index in range(4):
        await again.async_tick(now + timedelta(minutes=10, seconds=10 * index))
    assert plant.calls == [("number", "set_value", {"entity_id": EXPORT, "value": 11.5})]
    assert again.export_executor.state.phase == "idle" and not again.acting()
    assert hass.states.get(DISCHARGE).state == "23.04" and hass.states.get(SWITCH).state == "off"


async def test_a_stored_export_control_read_past_the_registry_keeps_its_device_as_a_battery_control_does(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    # A registry lookup that finds nothing (right after a restart, say): both instances read the entities they
    # stored, each with the device the instance took them on, which a write by a device's service needs.
    site, controller, _plant_calls = await _site(hass, monkeypatch, hass_storage)
    _export_limit(hass)
    control = await _started(hass, site, controller, plan_source=_hold, sell_source=lambda _now: -12.0)
    now = await _looks(control, dt_util.now(), 6)
    battery, export = control.executor, control.export_executor
    assert battery.state.phase == "active" and export.state.phase == "active"
    assert export.state.entities == {"export_limit": EXPORT}
    assert battery.state.device_id is not None and export.state.device_id == battery.state.device_id
    battery_patch.patch(
        monkeypatch, "read_export_facts", lambda _hass, _config: (control.facts, {}, export.control)
    )
    battery_patch.patch(monkeypatch, "read_role_reads", lambda _hass, _config, _control: {})
    seen = control.export_inputs(now, export.control).reads
    assert set(seen) == {"export_limit"}
    assert seen["export_limit"].entity_id == EXPORT and seen["export_limit"].state == "0"
    assert seen["export_limit"].device_id == export.state.device_id
    own = control._reads(battery.control)
    assert set(own) == set(battery.state.entities) and own
    assert {read.device_id for read in own.values()} == {battery.state.device_id}


async def test_the_export_limit_is_taken_beside_spotnav_s_own_battery_control_and_kept_through_its_hand_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    _export_limit(hass)
    plan: dict[str, Any] = {"now": ("hold", 0.0, None)}
    sell = {"now": 3.0}
    control = await _started(hass, site, controller, plan_source=lambda _now: plan["now"], sell_source=lambda _now: sell["now"])
    now = dt_util.now()
    for index in range(4):
        await control.async_tick(now + timedelta(seconds=10 * index))
    assert hass.states.get(SWITCH).state == "on" and hass.states.get(WORK_MODE).state == "remote_ems"
    assert control.export_inputs(now, control.export_executor.control).sibling_active
    # A negative price while SpotNav's own battery control holds Remote EMS: the export limit is still taken.
    sell["now"] = -12.0
    plant.calls.clear()
    for index in range(4):
        await control.async_tick(now + timedelta(minutes=1, seconds=10 * index))
    assert plant.calls == [("number", "set_value", {"entity_id": EXPORT, "value": 0.0})]
    assert control.export_executor.state.phase == "active"
    # The battery is handed back (Remote EMS off): the export limit stays at 0 kW, SpotNav's.
    plan["now"] = ("self_consume", 0.0, None)
    plant.calls.clear()
    for index in range(6):
        await control.async_tick(now + timedelta(minutes=2, seconds=10 * index))
    assert hass.states.get(SWITCH).state == "off" and control.executor.state.phase == "idle"
    assert all(data.get("entity_id") != EXPORT for _domain, _service, data in plant.calls)
    assert hass.states.get(EXPORT).state == "0" and control.export_executor.state.phase == "active"
    assert not control.export_inputs(now, control.export_executor.control).sibling_active


async def test_a_stop_and_a_restart_hand_the_battery_back_before_the_export_limit(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    _export_limit(hass)
    control = await _started(hass, site, controller, plan_source=_hold, sell_source=lambda _now: -12.0)
    now = dt_util.now()
    for index in range(6):
        await control.async_tick(now + timedelta(seconds=10 * index))
    assert hass.states.get(CHARGE).state == "0" and hass.states.get(EXPORT).state == "0"

    def order() -> tuple[int, int]:
        ids = [data.get("entity_id") for _domain, _service, data in plant.calls]
        battery = max(index for index, entity_id in enumerate(ids) if entity_id in (SWITCH, MODE, CHARGE))
        return battery, ids.index(EXPORT)

    plant.calls.clear()
    await control.async_stop()
    battery_last, export_first = order()
    assert battery_last < export_first, plant.calls
    # Again, now as a restart finds both snapshots stored.
    for index in range(6):
        await control.async_tick(dt_util.now() + timedelta(hours=1, seconds=10 * index))
    assert hass.states.get(CHARGE).state == "0" and hass.states.get(EXPORT).state == "0"
    plant.calls.clear()
    again = BatteryControl(hass, controller, plan_source=_hold)
    await again.async_start()
    battery_last, export_first = order()
    assert battery_last < export_first, plant.calls


async def test_the_export_limit_is_never_written_while_shadow_only(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    _export_limit(hass)
    control = BatteryControl(hass, controller, plan_source=lambda _now: None, sell_source=lambda _now: -12.0)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=True)
    with pytest.raises(ControlNotReachable):
        await control.async_export_tick()
    await control.async_look()
    await control.async_stop()
    assert plant.calls == [] and hass.states.get(EXPORT).state == "11.5"


# --- the verification routine through the shell -------------------------------------------------------------------


async def _looks(control: BatteryControl, start, count: int, step_s: float = 10.0):
    now = start
    for _ in range(count):
        await control.async_look(now)
        now += timedelta(seconds=step_s)
    return now


async def test_enabling_runs_the_check_and_control_runs_the_plan_only_once_it_passed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=False)
    now = await _looks(control, dt_util.now(), 1)
    assert control.state() == "verifying" and control.status()["line"] == "checking"
    assert control.status()["verification"]["mode"] == "hold"
    now = await _looks(control, now, 400)
    report = control.report()
    assert gate.report_status(report) == "passed", report
    assert {mode: row["outcome"] for mode, row in report["modes"].items()} == {
        "hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored",
    }
    assert control.state() == "on" and control.allowed() == {"hold", "grid_charge", "discharge_house", "export_discharge"}
    # Now the plan runs: a grid charge at 3 kW.
    await _looks(control, now + timedelta(minutes=5), 6)
    assert hass.states.get(MODE).state == "Command Charging (Grid First)" and hass.states.get(CHARGE).state == "3"
    # The report is stored per firmware key and survives a restart.
    stored = hass_storage[store_key(site.entry_id)]["data"]["reports"]
    assert gate.report_status(stored[control.firmware_key()]) == "passed"


async def test_a_battery_that_does_not_hold_fails_the_check_and_control_stays_off(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    plant.obeys = False
    control = BatteryControl(hass, controller, plan_source=_hold)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=False)
    now = await _looks(control, dt_util.now(), 300)
    assert control.state() == "failed" and control.allowed() == frozenset()
    assert control.status()["line"] == "failed:hold:ignored"
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"
    plant.calls.clear()
    await _looks(control, now + timedelta(hours=2), 6)
    assert plant.calls == [], "no plan action and no new check without the person turning it on again"
    # Off and on again: the check runs again.
    _options(hass, site, enabled=False)
    await _looks(control, now + timedelta(hours=3), 1)
    _options(hass, site, enabled=True)
    await _looks(control, now + timedelta(hours=4), 1)
    assert control.state() == "verifying"


async def test_the_routine_check_waits_while_a_deyes_time_of_use_table_is_held(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """A table sale discharges the battery with the executor idle: the check would judge the battery with the sale
    slot still in the inverter, and the table's paced writes would overlap its own. It waits (`time_of_use`) while
    the table is held, and starts at the first look after it is not."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    held = {"table": True}
    monkeypatch.setattr(BatteryControl, "_tou_holds", lambda self: held["table"])
    control = BatteryControl(hass, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=False)
    now = await _looks(control, dt_util.now(), 3)
    assert control.verification is None and control.waiting_for == "time_of_use"
    held["table"] = False
    await _looks(control, now, 1)
    assert control.state() == "verifying"


def _plant_house(hass: HomeAssistant, load_w: str, pv_w: str) -> dict[str, str]:
    """The plant's own house load and solar power (`adapters` `plant_load_power`, `plant_pv_power`) on its device."""
    owner = hass.config_entries.async_get_entry("ENTRY")
    registry = er.async_get(hass)
    battery = registry.async_get(SIGEN["battery"])
    assert owner is not None and battery is not None
    found = {}
    for key, watts in (("plant_total_load_power", load_w), ("plant_photovoltaic_power", pv_w)):
        entry = registry.async_get_or_create(
            "sensor", "sigen", f"ENTRY_sigen_plant_{key}", device_id=battery.device_id, config_entry=owner,
            suggested_object_id=f"sigen_plant_{key}",
        )
        hass.states.async_set(entry.entity_id, watts, {"unit_of_measurement": "W"})
        found[key] = entry.entity_id
    return found


async def test_a_site_without_grid_power_judges_the_discharge_on_the_plants_own_house(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], freezer: Any
) -> None:
    """A site that measures only its currents (no grid power): the discharge for the house is judged on the plant's
    own house load less its solar power, as the site's grid import less the battery's charge would be. The clock
    follows the looks and the integration reports both every poll, so their age at each look is a poll's."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    monkeypatch.setattr(BatteryControl, "_grid_import_kw", lambda self: None)
    ids = _plant_house(hass, f"{HOUSE_KW * 1000:g}", "0")
    control = BatteryControl(hass, controller)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=False)
    now = dt_util.now()
    for _ in range(250):
        freezer.move_to(now)
        for entity_id, watts in ((ids["plant_total_load_power"], f"{HOUSE_KW * 1000:g}"),
                                 (ids["plant_photovoltaic_power"], "0")):
            hass.states.async_set(entity_id, watts, {"unit_of_measurement": "W"}, force_update=True)
        await control.async_look(now)
        now += timedelta(seconds=10)
    report = control.report()
    assert {mode: row["outcome"] for mode, row in report["modes"].items()} == {
        "hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored",
    }
    await control.async_shutdown()


async def test_the_plants_own_house_counts_only_while_both_readings_are_current(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], freezer: Any
) -> None:
    from custom_components.spotnav.battery.monitor import READING_MAX_AGE_S  # noqa: PLC0415

    _site_entry, controller, _plant_fake = await _site(hass, monkeypatch, hass_storage)
    ids = _plant_house(hass, "1800", "300")
    control = BatteryControl(hass, controller)
    facts = control._read_facts()
    assert (facts.plant_load_kw, facts.plant_pv_kw) == (1.8, 0.3)
    house = control._plant_house_net_kw
    assert house(facts, dt_util.utcnow()) == pytest.approx(1.5)
    # The sun's reading not reported for longer than a battery reading may be: no house, never the load alone.
    freezer.tick(READING_MAX_AGE_S / 2)
    hass.states.async_set(ids["plant_total_load_power"], "1800", {"unit_of_measurement": "W"}, force_update=True)
    freezer.tick(READING_MAX_AGE_S / 2 + 1.0)
    assert house(facts, dt_util.utcnow()) is None
    # Reckoned at the look's own time, not the clock's: a look a minute earlier found both current.
    assert house(facts, dt_util.utcnow() - timedelta(minutes=1)) == pytest.approx(1.5)
    hass.states.async_set(ids["plant_photovoltaic_power"], "300", {"unit_of_measurement": "W"}, force_update=True)
    assert house(facts, dt_util.utcnow()) == pytest.approx(1.5)
    # Either not read (gone from the facts' sources, or no value): none.
    assert house(replace(facts, plant_pv_kw=None), dt_util.utcnow()) is None
    assert house(replace(facts, sources={}), dt_util.utcnow()) is None
    assert house(replace(facts, plant_load_kw=math.nan), dt_util.utcnow()) is None
    hass.states.async_remove(ids["plant_total_load_power"])
    assert house(facts, dt_util.utcnow()) is None
    await control.async_shutdown()


async def test_a_mode_that_cannot_be_judged_now_is_tried_again_later_not_failed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    house = {"known": False}
    monkeypatch.setattr(
        BatteryControl, "_grid_import_kw", lambda self: HOUSE_KW + plant.power_kw() if house["known"] else None
    )
    control = BatteryControl(hass, controller)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=False)
    started = dt_util.now()
    now = await _looks(control, started, 250)
    report = control.report()
    assert control.verification is None and report["attempts"] == 1
    assert report["modes"]["discharge_house"]["outcome"] == "not_judgeable:house_deficit_unknown"
    assert gate.report_status(report) == "passed" and control.allowed() == {"hold", "grid_charge"}
    # Too soon for another run; an hour on, only the open mode (and the hand-back check) is tried.
    house["known"] = True
    await _looks(control, now, 2)
    assert control.verification is None and control.waiting_for == "retry_gap"
    now = await _looks(control, started + timedelta(hours=1, minutes=1), 1)
    assert [result.mode for result in control.verification.results] == ["discharge_house", "normal"]
    await _looks(control, now, 200)
    assert control.report()["modes"]["discharge_house"]["outcome"] == "obeyed"
    assert control.allowed() == {"hold", "grid_charge", "discharge_house", "export_discharge"} and control.report()["attempts"] == 2


async def test_no_check_runs_while_the_firmware_was_never_read(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    hass.states.async_remove(FIRMWARE)
    _forget_firmware_key(hass_storage, site)
    control = BatteryControl(hass, controller, plan_source=lambda _now: None)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=False)
    await _looks(control, dt_util.now(), 20)
    status = control.status()
    assert status["battery_found"] is True, "a plant's battery is named in the status"
    assert control.verification is None and plant.calls == []
    assert status["state"] == "waiting" and status["line"] == "waiting:firmware_unknown"
    assert "firmware_unknown" in status["needs"]
    # Nor a hardware test: a pass on an unknown firmware could never be kept.
    assert control.hardware_test_refusal() == "needs:firmware_unknown"
    # The firmware reads: the check starts.
    hass.states.async_set(FIRMWARE, "V100R001C21SPC117")
    await _looks(control, dt_util.now() + timedelta(minutes=5), 1)
    assert control.state() == "verifying" and "firmware_unknown" not in control.status()["needs"]


async def test_normal_left_open_is_judged_on_a_hold_written_again(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller, plan_source=lambda _now: None)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=False)
    control._enabled_seen = True
    _passed(control, normal="skipped")
    control.reports[control.firmware_key()]["last_run_at"] = (dt_util.now() - timedelta(hours=3)).isoformat()
    assert control.state() == "waiting"
    now = await _looks(control, dt_util.now(), 1)
    assert [result.mode for result in control.verification.results] == ["hold", "normal"]
    await _looks(control, now, 200)
    assert control.report()["modes"]["normal"]["outcome"] == "restored" and control.state() == "on"
    assert any(call[2].get("entity_id") == CHARGE and call[2].get("value") == 0.0 for call in plant.calls)
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"


async def test_a_firmware_change_keeps_the_hold_and_checks_again_once_the_plan_lets_go(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """Control never stops because of an update (`tests/test_battery_reverify.py` has the rule's other cases)."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    plan = {"slot": _hold(None)}
    control = await _started(hass, site, controller, plan_source=lambda _now: plan["slot"])
    noon = dt_util.as_local(dt_util.now()).replace(hour=12, minute=0)
    await _looks(control, noon, 6)
    assert control.executor.state.phase == "active"
    hass.states.async_set(FIRMWARE, "V100R001C21SPC118")
    await _looks(control, noon + timedelta(minutes=1), 6)
    assert control.executor.state.phase == "active" and hass.states.get(SWITCH).state == "on"
    assert control.state() == "on" and control.status()["line"] == "waiting_after_update:executor_busy"
    plan["slot"] = None
    await _looks(control, noon + timedelta(minutes=2), 12)
    assert control.state() == "verifying" and control.status()["line"] == "checking_after_update"


async def test_a_look_writes_nothing_once_the_opt_in_is_turned_off_under_it(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    flipped = {"done": False}
    original = BatteryControl._control_slot

    def flip(self, now, options):
        # Another path writes the entry after the look read the options and found control on (the slot is asked for
        # only then): the step's own gate reads them again before it writes.
        assert options.enabled and self._lock.locked()
        if not flipped["done"]:
            flipped["done"] = True
            _options(hass, site, enabled=False)
        return original(self, now, options)

    monkeypatch.setattr(BatteryControl, "_control_slot", flip)
    await control.async_look(dt_util.now())
    assert flipped["done"] and plant.calls == []
    assert not any(row["kind"] in ("enter", "write") for row in control.log)


async def test_a_settings_write_waits_for_the_look_in_progress(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    await control._lock.acquire()
    update = asyncio.ensure_future(control.async_update_options({gate.CONF_ENABLED: False}))
    await asyncio.sleep(0.01)
    assert not update.done() and control.options().enabled, "the entry is written only under the lock"
    control._lock.release()
    await update
    assert not control.options().enabled


# --- a part of the site that raises ---------------------------------------------------------------------------------


async def test_a_held_car_read_that_raises_neither_stops_the_look_nor_blocks_the_hand_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active"

    def boom(self, charger):
        raise RuntimeError("site read failed")

    monkeypatch.setattr(type(controller), "load_balancing_limit", boom)
    inputs = control.inputs(dt_util.now(), control.executor.control)
    assert inputs.car_first and not inputs.car_held, "the cautious defaults"
    await _looks(control, dt_util.now() + timedelta(minutes=2), 3)
    assert control._failed_looks == 0 and control.executor.state.phase == "active"
    status = await control.async_update_options({gate.CONF_ENABLED: False})
    assert status["state"] == "off"
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"


async def test_a_stop_hands_back_on_the_fewest_reads_when_the_look_s_inputs_raise(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active"

    def boom(self, now, control, **kwargs):
        raise RuntimeError("site read failed")

    monkeypatch.setattr(BatteryControl, "inputs", boom)
    await control.async_update_options({gate.CONF_ENABLED: False})  # does not raise
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"
    assert control.executor.state.phase == "idle" and not control.executor.state.holds_snapshot


async def test_looks_that_keep_failing_hand_the_plant_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    now = await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active"

    def boom(self, now, options):
        raise RuntimeError("plan read failed")

    monkeypatch.setattr(BatteryControl, "_control_slot", boom)
    now = await _looks(control, now, control_module.FAILED_LOOKS_HAND_BACK - 1)
    assert hass.states.get(CHARGE).state == "0", "a failure or two is waited out"
    await _looks(control, now, 6)
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"
    assert not control.executor.state.holds_snapshot


# --- the owner's answers --------------------------------------------------------------------------------------------


async def test_a_plant_in_ai_mode_is_only_watched_without_the_acknowledgement(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    hass.states.async_set(WORK_MODE, "ai_mode")
    control = await _started(hass, site, controller, plan_source=_hold)
    await _looks(control, dt_util.now(), 4)
    assert plant.calls == []
    status = control.status()
    assert "ai_takeover_ack" in status["needs"] and status["line"] == "watching:ai_mode"


def _preheat_switch(hass: HomeAssistant, state: str, cells: str) -> str:
    """The `sigen` integration's "ESS Preheating Enable" switch on the plant's device, and the cells at `cells` °C."""
    registry = er.async_get(hass)
    battery = registry.async_get(SIGEN["battery"])
    assert battery is not None
    entry = registry.async_get_or_create(
        "switch", "sigen", "ENTRY_sigen_plant_plant_ess_preheating_enable", device_id=battery.device_id,
        config_entry=hass.config_entries.async_get_entry("ENTRY"), suggested_object_id="sigen_plant_ess_preheating_enable",
    )
    hass.states.async_set(entry.entity_id, state)
    hass.states.async_set("sensor.sigen_plant_ess_average_cell_temperature", cells, {"unit_of_measurement": "°C"})
    return entry.entity_id


async def test_a_cold_battery_with_preheating_off_gets_one_line_while_under_control_and_nothing_is_written(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    switch = _preheat_switch(hass, "off", "2.1")
    control = await _started(hass, site, controller, plan_source=_hold)
    _passed(control)
    now = await _looks(control, dt_util.now(), 2)
    assert control.status()["preheat"] is None, "half an hour first"
    now = await _looks(control, now + timedelta(minutes=31), 2)
    line = control.status()["preheat"]
    assert line is not None and line["code"] == "off" and line["entity_id"] == switch and line["cell_c"] == 2.1
    assert line["device_id"] is not None
    assert [event["kind"] for event in control.log if event["kind"].startswith("preheat")] == ["preheat_shown"]
    assert all(call[2].get("entity_id") != switch for call in plant.calls), "the heater is never written"
    # Turned on by the person: the line clears itself.
    hass.states.async_set(switch, "on")
    await _looks(control, now, 1)
    assert control.status()["preheat"] is None
    assert control.snapshot()["preheat"]["counts"] == {"shown_off": 1}


async def test_with_the_acknowledgement_ai_mode_is_taken_over_and_turning_off_leaves_the_reminder(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    hass.states.async_set(WORK_MODE, "ai_mode")
    control = await _started(hass, site, controller, plan_source=_hold)
    _options(hass, site, ai_takeover_ack=True)
    now = await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active" and hass.states.get(CHARGE).state == "0"
    assert control.took_from_ai
    status = await control.async_update_options({gate.CONF_ENABLED: False})
    # Handed back before the answer, to Maximum Self Consumption (Remote EMS off), with the reminder for the card.
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(WORK_MODE).state == "max_self_consumption"
    assert hass.states.get(DISCHARGE).state == "23.04"
    assert [note["code"] for note in status["notes"]] == ["ai_mode_back"]
    # The person sets AI mode again in the app: the reminder is done.
    hass.states.async_set(WORK_MODE, "ai_mode")
    await _looks(control, now + timedelta(minutes=1), 1)
    assert control.status()["notes"] == []


def _keeps_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """The plant's recipe as one whose optimiser stays set and runs again after a hand-back (an Emaldo box's planner,
    `BrandControl.takeover_keeps_mode`), on the Sigenergy rig."""
    original = commands_module.control_for

    def keeps(brand: Any, *args: Any) -> Any:
        found = original(brand, *args)
        return None if found is None else replace(found, takeover_keeps_mode=True)

    battery_patch.patch(monkeypatch, "control_for", keeps)


async def test_a_planner_that_stays_set_is_asked_as_the_planners_takeover_and_leaves_no_reminder(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    _keeps_mode(monkeypatch)
    hass.states.async_set(WORK_MODE, "ai_mode")
    control = await _started(hass, site, controller, plan_source=_hold)
    now = await _looks(control, dt_util.now(), 4)
    status = control.status()
    assert "planner_takeover_ack" in status["needs"] and "ai_takeover_ack" not in status["needs"]
    assert status["line"] == "watching:planner"
    _options(hass, site, ai_takeover_ack=True)
    now = await _looks(control, now, 6)
    assert control.executor.state.phase == "active" and control.took_from_ai
    status = await control.async_update_options({gate.CONF_ENABLED: False})
    assert status["notes"] == [], "nothing to set again: the planner was never turned off"
    await _looks(control, now + timedelta(minutes=1), 2)
    assert control.status()["notes"] == []


async def test_a_takeover_from_ai_mode_that_lands_late_still_leaves_the_reminder(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    # Remote EMS on is written and never shows: handed back with the plant still in AI mode. It lands within the
    # hour and is turned off again, which leaves the plant in Maximum Self Consumption: out of AI mode by SpotNav.
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    hass.states.async_set(WORK_MODE, "ai_mode")
    control = await _started(hass, site, controller, plan_source=_hold)
    _options(hass, site, ai_takeover_ack=True)
    turn_on = plant._handler("switch", "turn_on")
    dropped: list[dict[str, Any]] = []

    async def drop(call: ServiceCall) -> None:
        dropped.append(dict(call.data))

    hass.services.async_register("switch", "turn_on", drop)
    now = await _looks(control, dt_util.now(), 12)
    assert dropped and control.executor.state.phase == "blocked" and "remote_ems" in control.executor.state.late
    assert hass.states.get(WORK_MODE).state == "ai_mode" and hass.states.get(SWITCH).state == "off"
    assert control.took_from_ai, "kept while the takeover's switch may still land"
    await turn_on(ServiceCall(hass, "switch", "turn_on", {"entity_id": SWITCH}))  # it lands
    assert hass.states.get(WORK_MODE).state == "remote_ems"
    now = await _looks(control, now, 6)
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(WORK_MODE).state == "max_self_consumption"
    status = await control.async_update_options({gate.CONF_ENABLED: False})
    assert [note["code"] for note in status["notes"]] == ["ai_mode_back"]
    # The person sets AI mode again in the app: the reminder is done.
    hass.states.async_set(WORK_MODE, "ai_mode")
    await _looks(control, now + timedelta(minutes=1), 1)
    assert control.status()["notes"] == [] and not control.took_from_ai


async def test_a_takeover_from_ai_mode_that_never_lands_leaves_no_reminder(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    hass.states.async_set(WORK_MODE, "ai_mode")
    control = await _started(hass, site, controller, plan_source=_hold)
    _options(hass, site, ai_takeover_ack=True)

    async def drop(_call: ServiceCall) -> None:
        return

    hass.services.async_register("switch", "turn_on", drop)
    now = await _looks(control, dt_util.now(), 12)
    assert control.executor.state.late and control.took_from_ai
    # Turned off while it is only watched, the plant still in AI mode: no reminder to set what is set.
    status = await control.async_update_options({gate.CONF_ENABLED: False})
    assert status["notes"] == [] and hass.states.get(WORK_MODE).state == "ai_mode"
    # Past the time it may land in (`executor.LATE_S`), watched with control off too: the plant never left AI mode.
    await _looks(control, now + timedelta(hours=1, minutes=1), 2)
    assert not control.executor.state.late and not control.took_from_ai
    assert control.status()["notes"] == [] and hass.states.get(WORK_MODE).state == "ai_mode"


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("lands", [True, False])
async def test_a_takeover_that_lands_after_control_was_turned_off_leaves_the_reminder_then(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], lands: bool, restart: bool
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    hass.states.async_set(WORK_MODE, "ai_mode")
    control = await _started(hass, site, controller, plan_source=_hold)
    _options(hass, site, ai_takeover_ack=True)
    turn_on = plant._handler("switch", "turn_on")

    async def drop(_call: ServiceCall) -> None:
        return

    hass.services.async_register("switch", "turn_on", drop)
    now = await _looks(control, dt_util.now(), 12)
    assert control.executor.state.late and hass.states.get(WORK_MODE).state == "ai_mode"
    # Turned off while the switch's write is only watched: nothing to set again yet, but the reminder is owed.
    status = await control.async_update_options({gate.CONF_ENABLED: False})
    assert status["notes"] == [] and control.ai_reminder_owed
    if restart:
        await control.async_save()
        control = BatteryControl(hass, controller, plan_source=_hold)
        await control.async_start()
        assert control.took_from_ai and control.ai_reminder_owed, "kept over a restart"
    if lands:
        await turn_on(ServiceCall(hass, "switch", "turn_on", {"entity_id": SWITCH}))
        now = await _looks(control, now + timedelta(minutes=5), 6)
        # Turned off again with control off: Maximum Self Consumption, by SpotNav's doing, and said.
        assert hass.states.get(SWITCH).state == "off" and hass.states.get(WORK_MODE).state == "max_self_consumption"
        assert [note["code"] for note in control.status()["notes"]] == ["ai_mode_back"]
        assert not control.ai_reminder_owed
        # The person sets AI mode again: done.
        hass.states.async_set(WORK_MODE, "ai_mode")
        await _looks(control, now, 2)
        assert control.status()["notes"] == [] and not control.took_from_ai
    else:
        await _looks(control, now + timedelta(hours=1, minutes=1), 3)
        assert control.status()["notes"] == [] and hass.states.get(WORK_MODE).state == "ai_mode"
        assert not control.took_from_ai and not control.ai_reminder_owed


async def test_a_mode_the_person_chose_while_a_takeover_was_watched_leaves_no_ai_mode_reminder(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    hass.states.async_set(WORK_MODE, "ai_mode")
    control = await _started(hass, site, controller, plan_source=_hold)
    _options(hass, site, ai_takeover_ack=True)

    async def drop(_call: ServiceCall) -> None:
        return

    hass.services.async_register("switch", "turn_on", drop)
    now = await _looks(control, dt_util.now(), 12)
    status = await control.async_update_options({gate.CONF_ENABLED: False})
    assert status["notes"] == [] and control.ai_reminder_owed and control.executor.state.late
    # The person picks another mode in the app while the takeover's write is still watched; it never lands.
    hass.states.async_set(WORK_MODE, "time_based_control")
    await _looks(control, now + timedelta(hours=1, minutes=1), 3)
    assert not control.executor.state.late and hass.states.get(SWITCH).state == "off"
    assert control.status()["notes"] == [], "never a reminder about a mode the person chose"
    assert not control.ai_reminder_owed
    hass.states.async_set(WORK_MODE, "max_self_consumption")
    await _looks(control, now + timedelta(hours=1, minutes=2), 2)
    assert control.status()["notes"] == [], "nor later, once the person changes it again"


async def test_withdrawing_the_acknowledgement_hands_an_ai_mode_takeover_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    hass.states.async_set(WORK_MODE, "ai_mode")
    control = await _started(hass, site, controller, plan_source=_hold)
    _options(hass, site, ai_takeover_ack=True)
    now = await _looks(control, dt_util.now(), 6)
    assert control.took_from_ai and hass.states.get(CHARGE).state == "0"
    status = await control.async_update_options({gate.CONF_AI_TAKEOVER_ACK: False})
    now = await _looks(control, now, 6)
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"
    status = control.status()
    assert [note["code"] for note in status["notes"]] == ["ai_mode_back"]
    assert "ai_takeover_ack" in status["needs"] and status["line"] == "watching:ai_mode"
    # Not taken again from Maximum Self Consumption; once AI mode is back, only watched.
    plant.calls.clear()
    now = await _looks(control, now + timedelta(minutes=10), 6)
    assert plant.calls == []
    hass.states.async_set(WORK_MODE, "ai_mode")
    await _looks(control, now, 3)
    assert plant.calls == [] and not control.took_from_ai and control.status()["notes"] == []


async def test_back_to_shadow_only_after_an_ai_mode_takeover_leaves_the_reminder(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    hass.states.async_set(WORK_MODE, "ai_mode")
    control = await _started(hass, site, controller, plan_source=_hold)
    _options(hass, site, ai_takeover_ack=True)
    await _looks(control, dt_util.now(), 6)
    assert control.took_from_ai
    status = await control.async_update_options({gate.CONF_SHADOW_ONLY: True})
    assert hass.states.get(WORK_MODE).state == "max_self_consumption"
    assert [note["code"] for note in status["notes"]] == ["ai_mode_back"]


async def test_a_check_that_fails_after_an_ai_mode_takeover_leaves_the_reminder(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    hass.states.async_set(WORK_MODE, "ai_mode")
    plant.obeys = False
    control = BatteryControl(hass, controller, plan_source=_hold)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=False, ai_takeover_ack=True)
    await _looks(control, dt_util.now(), 300)
    status = control.status()
    assert status["state"] == "failed" and hass.states.get(WORK_MODE).state == "max_self_consumption"
    assert [note["code"] for note in status["notes"]] == ["ai_mode_back"]


IMPORT_LIMIT = "number.sigen_plant_grid_import_limitation"


def _import_limit(hass: HomeAssistant, state: str) -> None:
    """The plant's Grid Import Limitation (register 40040), enabled and reading `state` kW."""
    registry = er.async_get(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id="ENTRY", identifiers={("sigen", "plant")})
    owner = hass.config_entries.async_get_entry("ENTRY")
    entry = registry.async_get_or_create(
        "number", "sigen", "ENTRY_sigen_plant_plant_grid_maximum_import_limitation", device_id=device.id,
        config_entry=owner, suggested_object_id="sigen_plant_grid_import_limitation",
    )
    assert entry.entity_id == IMPORT_LIMIT
    hass.states.async_set(IMPORT_LIMIT, state, {"unit_of_measurement": "kW"})


@pytest.mark.parametrize(
    ("fuse_a", "import_limit_acts", "limit", "written"),
    [
        # The default 4 kW peak on one phase leaves 5.7 A of 25 A (less the 2 A margin): 3.935 kW balanced.
        (25.0, False, None, "3.935"),
        # Shown to act and reading at most what keeps the worst phase under the fuse (7.93 kW in all with 4 kW on
        # one phase): only the live clamp on the measured headroom (started at 6.47 kW under the plant's cover of the
        # house, which is counted out of the headroom, and up after the dwell).
        (25.0, True, "7.5", "13.2"),
        # Shown to act but reading more than that (the plant limits the total, not each phase): the cap stays.
        (25.0, True, "10", "3.935"),
        (25.0, True, "100", "3.935"),
    ],
)
async def test_the_grid_charge_is_capped_per_phase_until_the_import_limit_is_shown_to_act_and_set_under_the_fuse(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], fuse_a: float,
    import_limit_acts: bool, limit: str | None, written: str,
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=fuse_a)
    if limit is not None:
        _import_limit(hass, limit)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    _options(hass, site, import_limit_acts=import_limit_acts)
    await _looks(control, dt_util.now(), 16)
    assert hass.states.get(CHARGE).state[:len(written)] == written
    assert any(row["kind"] == "restricted" for row in control.log) is (written != "13.2")


def _bounded_sigenergy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The owner's Sigenergy as a recipe whose charge limit entity bounds a grid charge (as Marstek's does)."""
    bounded = replace(commands_module.SIGENERGY_CONTROL, charge_power_bound="charge_limit")
    battery_patch.patch(monkeypatch, "control_for", lambda brand, variant=None: bounded.with_hold(variant))


async def test_a_live_grid_charge_and_the_plans_cap_never_pass_the_batterys_own_charge_power_entity(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    # The plan asks 15 kW, the fuse would allow 13.2 kW, the plant's charge limit entity stops at 1.5 kW.
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=25.0)
    _import_limit(hass, "7.5")
    old = hass.states.get(CHARGE)
    hass.states.async_set(CHARGE, old.state, {**old.attributes, "max": 1.5})
    # The shipping recipe names no bound: the entity's range is never read.
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    _options(hass, site, import_limit_acts=True)
    assert control.plan_grid_charge_cap(dt_util.now())[0] != 1.5
    _bounded_sigenergy(monkeypatch)
    control._look_id += 1
    assert control.plan_grid_charge_cap(dt_util.now()) == (1.5, control_module.RULE_CHARGE_POWER_ENTITY)
    await _looks(control, dt_util.now(), 16)
    assert hass.states.get(CHARGE).state == "1.5"
    assert any(row["kind"] == "restricted" and row["reason"] == "charge_power_entity" for row in control.log)
    # A bound under the least rate control commands (a range left at Home Assistant's default) is no bound.
    hass.states.async_set(CHARGE, hass.states.get(CHARGE).state, {**old.attributes, "max": 0.1})
    control._look_id += 1
    assert control.plan_grid_charge_cap(dt_util.now())[0] != 0.1
    await control.async_stop()


def _bare_control(brand: str, entities: dict[str, tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch) -> Any:
    """A control with only what `_within_charge_power` reads: the brand and the plant's entities by key."""
    from types import SimpleNamespace  # noqa: PLC0415

    battery_patch.patch(
        monkeypatch, "plant_entity_id",
        lambda _hass, _config, match: next(
            (entity_id for key, (entity_id, _attrs) in entities.items() if match.matches("number", f"ab12_{key}")), None
        ),
    )
    states = {entity_id: SimpleNamespace(attributes=attrs) for entity_id, attrs in entities.values()}
    control = BatteryControl.__new__(BatteryControl)
    control.hass = SimpleNamespace(states=SimpleNamespace(get=states.get))  # type: ignore[assignment]
    control.site = SimpleNamespace(config={})  # type: ignore[assignment]
    control.facts = SimpleNamespace(brand=brand, control_brand=brand)  # type: ignore[assignment]
    control.executor = None
    control._look_id, control._charge_bound = 0, None
    return control


def test_a_venus_a_s_1500_w_set_charge_power_caps_a_marstek_grid_charge_at_1_5_kw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control = _bare_control(
        "marstek", {"set_charge_power": ("number.venus_set_charge_power", {"max": 1500, "min": 0})}, monkeypatch
    )
    assert control._charge_entity_max_kw(commands_module.MARSTEK_CONTROL) == 1.5
    assert control._within_charge_power(None) == 1.5 and control._within_charge_power(1.0) == 1.0
    # A Venus E's 2500 W leaves the recipe's own 2.5 kW.
    control = _bare_control("marstek", {"set_charge_power": ("number.venus_set_charge_power", {"max": 2500})}, monkeypatch)
    assert control._within_charge_power(4.0) == 2.5


@pytest.mark.parametrize("brand", ["solax", "victron", "solaredge"])
def test_no_other_recipe_is_bounded_by_its_entitys_range(brand: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # A W role on an integration that leaves Home Assistant's default range (0..100) would read as 0.1 kW.
    control = commands_module.control_for(brand)
    assert control is not None and control.charge_power_bound is None
    bare = _bare_control(brand, {"any": ("number.any", {"min": 0, "max": 100})}, monkeypatch)
    # Every entity of the plant answers with that range.
    battery_patch.patch(monkeypatch, "plant_entity_id", lambda _hass, _config, _match: "number.any")
    assert bare._within_charge_power(5.0) == 5.0 and bare._within_charge_power(None) is None
    # Sungrow's forced power is a template number whose maximum is the package's own battery maximum (W).
    # Alpha ESS's Dispatch Power is signed (charge negative): its range is the Inverter AC Limit, read by its minimum.
    assert [c.brand for c in commands_module.CONTROLS if c.charge_power_bound is not None] == [
        "marstek", "kostal", "sungrow", "alphaess",
    ]


async def test_the_status_suggests_an_import_limit_that_covers_the_worst_phase_and_never_writes_it(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    # The total rule alone here: the per-phase hold as not recorded (it ships recorded for Sigenergy).
    _field_tested(monkeypatch, field_tested=False)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    # The limit's entity is disabled (the integration's default): nothing read, the suggestion still made.
    block = control.status()["grid_charge_cap"]["import_limit"]
    # Held per phase (`commands.ImportLimitPhases`): never while the owner's on-site test is not recorded.
    # The per-phase rule counts the site's own safety margin (1 A by default): 3 x 19 A x 231 V.
    unrecorded = {"max_kw": 13.16, "holds": False, "why": "not_field_tested", "entity_id": None, "set_kw": None}
    assert block == {"value_kw": None, "max_kw": 4.47, "suggested_kw": 4.4, "holds": False, "why": "sources_unknown",
                     "per_phase": unrecorded}
    await _looks(control, dt_util.now(), 1)
    # The fuse as three-phase power (13.8 kW), as left after the on-site test: read, and refused as a guard.
    _import_limit(hass, "13.8")
    _options(hass, site, import_limit_acts=True)
    cap = control.status()["grid_charge_cap"]
    assert cap["import_limit"] == {"value_kw": 13.8, "max_kw": 4.47, "suggested_kw": 4.4, "holds": False, "why": None,
                                   "per_phase": unrecorded}
    assert cap["rule"] == "conservative" and cap["cap_kw"] < gate.MIN_RATE_KW
    await _looks(control, dt_util.now(), 6)
    # No grid charge under a limit that lets one phase pass the fuse: the plan's charge is held, never charged.
    assert control.executor.state.action == "hold"
    assert all(call[2].get("value") in (0, 0.0) for call in plant.calls if call[0] == "number")
    assert not any(call[2].get("entity_id") == IMPORT_LIMIT for call in plant.calls)
    # Set to the suggested value by the person: the rule holds and the charge runs; SpotNav wrote the limit never.
    _import_limit(hass, "4.4")
    cap = control.status()["grid_charge_cap"]
    assert cap["import_limit"]["holds"] is True and cap["rule"] == "import_limit" and cap["cap_kw"] is None
    await _looks(control, dt_util.now() + timedelta(minutes=5), 6)
    assert hass.states.get(MODE).state == "Command Charging (Grid First)"
    assert not any(call[2].get("entity_id") == IMPORT_LIMIT for call in plant.calls)
    # A car that keeps its last 6 A if Home Assistant stops takes 12 A of the total: 4.4 kW no longer guards.
    monkeypatch.setattr(type(controller), "charger_allowed_a", lambda self, charger: 6.0)
    cap = control.status()["grid_charge_cap"]
    assert cap["import_limit"] == {"value_kw": 4.4, "max_kw": 1.7, "suggested_kw": 4.4, "holds": False, "why": None,
                                   "per_phase": {"max_kw": 13.16, "holds": False, "why": "not_field_tested", "entity_id": None, "set_kw": None}}
    assert cap["rule"] == "conservative"
    # Not shown to act on site: read and suggested, never in force.
    monkeypatch.setattr(type(controller), "charger_allowed_a", lambda self, charger: 0.0)
    _options(hass, site, import_limit_acts=False)
    assert control.status()["grid_charge_cap"]["import_limit"]["holds"] is False


@pytest.mark.parametrize(
    ("case", "why"),
    [("foreign_pv", "foreign_pv"), ("single_phase", "plant_not_three_phase"), ("dc_charger", "dc_charger"),
     ("unread", "sources_unknown")],
)
async def test_the_import_limit_rule_is_refused_where_the_plant_does_not_see_every_source_or_spread_evenly(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], case: str, why: str
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    _charger_lift_trusted(monkeypatch)
    _import_limit(hass, "4.0")
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    _options(hass, site, import_limit_acts=True)
    now = dt_util.now()
    await control._async_read_sources(now)
    assert control.status()["grid_charge_cap"]["import_limit"]["holds"] is True
    assert control.import_limit_guards() is True
    if case == "foreign_pv":
        # The Energy dashboard's sun is another inverter's (not an entity of the plant's integration entry).
        control._sources = (now, control._foreign_sun(("sensor.other_inverter_energy",)))
        assert control._foreign_sun(("sensor.sigen_plant_battery_power",)) is None
    elif case == "single_phase":
        monkeypatch.setattr(BatteryControl, "_plant_phases", lambda self, control: 1)
    elif case == "dc_charger":
        charger = hass.config_entries.async_get_entry((controller.config.get("charger_entry_ids") or [])[0])
        hass.config_entries.async_update_entry(charger, data={**charger.data, "current_control": "power"})
    else:
        control._sources = None
    cap = control.status()["grid_charge_cap"]
    assert cap["import_limit"]["holds"] is False and cap["import_limit"]["why"] == why
    assert cap["rule"] == "conservative" and control._grid_charge_cap_kw(now, control.options()) < gate.MIN_RATE_KW
    # The DC charger's own cap asks the same, except that the charger itself is no reason against it.
    assert control.import_limit_guards() is (case == "dc_charger")


async def test_a_charger_the_hardware_test_holds_counts_nothing_only_in_the_test_s_caps(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=40.0)
    control = await _started(hass, site, controller, plan_source=lambda _now: None)
    charger = (controller.config.get("charger_entry_ids") or [])[0]
    monkeypatch.setattr(type(controller), "charger_allowed_a", lambda self, entry_id: 16.0)
    counted: list[str] = []
    monkeypatch.setattr(
        type(controller.charger_test_hold), "counts_nothing", lambda self, entry_id: counted.append(entry_id) or True
    )
    now = dt_util.now()
    assert control._cars_allowed_a(held_off=True) == 16.0, "only while a hardware test runs"
    control._hw_run = True
    assert control._cars_allowed_a() == 16.0, "normal control never asks the hold"
    assert counted == []
    assert control._cars_allowed_a(held_off=True) == 0.0 and counted == [charger]
    held = control._phase_caps_kw(now, held_off=True)
    assert all(a >= b for a, b in zip(held, control._phase_caps_kw(now), strict=True))
    assert sum(held) > sum(control._phase_caps_kw(now)), "16 A more room on each phase"
    # Where the hold says the charger may not count nothing, it keeps its current.
    monkeypatch.setattr(type(controller.charger_test_hold), "counts_nothing", lambda self, entry_id: False)
    assert control._cars_allowed_a(held_off=True) == 16.0
    assert control._phase_caps_kw(now, held_off=True) == control._phase_caps_kw(now)
    control._hw_run = False


async def test_the_import_limit_guards_a_charger_only_while_it_holds_now_counting_the_other_chargers(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    _charger_lift_trusted(monkeypatch)
    control = await _started(hass, site, controller, plan_source=lambda _now: None)
    await control._async_read_sources(dt_util.now())
    charger = (controller.config.get("charger_entry_ids") or [])[0]
    # The person's word alone is not enough: the limit must read, and read little enough.
    _options(hass, site, import_limit_acts=True)
    assert control.import_limit_guards(without_charger=charger) is False, "the limit reads nothing"
    _import_limit(hass, "13.8")
    assert control.import_limit_guards(without_charger=charger) is False, "the fuse as power guards no phase"
    _import_limit(hass, "4.4")
    assert control.import_limit_guards(without_charger=charger) is True
    _options(hass, site, import_limit_acts=False)
    assert control.import_limit_guards(without_charger=charger) is False
    _options(hass, site, import_limit_acts=True)
    # The charger's own (lifted) current never undoes the lift; another charger's does.
    monkeypatch.setattr(type(controller), "charger_allowed_a", lambda self, entry_id: 30.0)
    assert control.import_limit_guards(without_charger=charger) is True
    assert control.import_limit_guards(without_charger="another") is False
    assert control._cars_allowed_a(without=charger) == 0.0 and control._cars_allowed_a() == 30.0
    # Anything that cannot be read: not guarded.
    monkeypatch.setattr(type(controller.phase_peaks), "learned", lambda self, now: 1 / 0)
    assert control.import_limit_guards(without_charger=charger) is False


def _sigen_entity(hass: HomeAssistant, domain: str, key: str, object_id: str, state: str | None) -> str:
    """An entity of the owner's plant by its `sigen` unique-id key, enabled and reading `state` (`None`: disabled,
    the integration's default for these)."""
    registry = er.async_get(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id="ENTRY", identifiers={("sigen", "plant")})
    entry = registry.async_get_or_create(
        domain, "sigen", f"ENTRY_sigen_plant_{key}", device_id=device.id,
        config_entry=hass.config_entries.async_get_entry("ENTRY"), suggested_object_id=object_id,
    )
    registry.async_update_entity(
        entry.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION if state is None else None
    )
    if state is None:
        hass.states.async_remove(entry.entity_id)
    else:
        hass.states.async_set(entry.entity_id, state)
    return entry.entity_id


def _per_phase_plant(hass: HomeAssistant, **states: str | None) -> None:
    """The readings a limit held per phase needs, as on the owner's plant: independent phase power control on, the
    grid sensor online, the Output Type three-phase with neutral."""
    readings = {"switch": "on", "grid_sensor": "online", "output_type": "l1_l2_l3_n"} | states
    _sigen_entity(hass, "switch", "plant_independent_phase_power_control_enable",
                  "sigen_plant_independent_phase_power_control", readings["switch"])
    _sigen_entity(hass, "sensor", "plant_grid_sensor_status", "sigen_plant_grid_sensor_status",
                  readings["grid_sensor"])
    _sigen_entity(hass, "sensor", "inverter_output_type", "sigen_inverter_output_type", readings["output_type"])


def _charger_lift_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sigenergy's import limit as if also shown to act in the plant's own mode, where a charger's lift runs (the
    shipped recipe records it in the grid charge only: `commands.ImportLimitTrust`)."""
    trust = replace(
        commands_module.SIGENERGY_IMPORT_LIMIT_TRUST,
        acts_in=commands_module.SIGENERGY_IMPORT_LIMIT_TRUST.acts_in | {"self_consume"},
    )
    monkeypatch.setattr(commands_module, "CONTROLS", tuple(
        replace(c, import_limit_trust=trust) if c.brand == "sigenergy" else c for c in commands_module.CONTROLS
    ))


def _field_tested(monkeypatch: pytest.MonkeyPatch, **changes: Any) -> None:
    """The recipe with the owner's on-site test of the per-phase hold recorded (it ships unrecorded)."""
    phases = replace(commands_module.SIGENERGY_IMPORT_LIMIT_PHASES, **({"field_tested": True} | changes))
    tested = replace(commands_module.SIGENERGY_CONTROL, import_limit_phases=phases)
    monkeypatch.setattr(
        commands_module, "CONTROLS",
        tuple(tested if c is commands_module.SIGENERGY_CONTROL else c for c in commands_module.CONTROLS),
    )


def test_the_shipped_recipe_records_the_owner_s_test_of_the_limit_held_per_phase() -> None:
    phases = commands_module.SIGENERGY_CONTROL.import_limit_phases
    assert phases is not None and phases.field_tested is True
    assert phases.sensor_online == "online" and phases.output_type == "l1_l2_l3_n"


@pytest.mark.parametrize(
    ("case", "why"),
    [
        ("held", None),
        ("unrecorded", "not_field_tested"),
        ("not_said", "not_said_to_act"),
        ("switch_off", "phase_control_off"),
        ("switch_unread", "phase_control_off"),
        ("sensor_offline", "grid_sensor_offline"),
        ("sensor_unread", "grid_sensor_offline"),
        ("output_unread", "output_type_unread"),
        ("single_phase", "plant_not_three_phase"),
        ("no_neutral", "output_type_not_supported"),
        ("foreign_pv", "foreign_pv"),
        ("sources_unread", "sources_unknown"),
        ("dc_charger", "dc_charger"),
        ("too_high", None),
        ("unset", None),
        ("car", None),
    ],
)
async def test_a_limit_held_per_phase_lifts_the_cap_only_while_every_condition_reads_so(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], case: str, why: str | None
) -> None:
    """The owner's 20 A fuse, where the cap leaves no grid charge at all: a limit held per phase at most 3 x (20 - 2)
    A x 231 V (12.47 kW) lifts it, with the recipe's fact recorded and the site's own word that its limit acts."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    _field_tested(monkeypatch, field_tested=case != "unrecorded")
    _per_phase_plant(hass, **{
        "switch_off": {"switch": "off"}, "switch_unread": {"switch": None}, "sensor_offline": {"grid_sensor": "offline"},
        "sensor_unread": {"grid_sensor": None}, "output_unread": {"output_type": None},
        "single_phase": {"output_type": "l_n"}, "no_neutral": {"output_type": "l1_l2_l3"},
    }.get(case, {}))
    if case != "unset":
        _import_limit(hass, "13.8" if case == "too_high" else "12.4")
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    now = dt_util.now()
    await control._async_read_sources(now)
    if case == "foreign_pv":
        control._sources = (now, control._foreign_sun(("sensor.other_inverter_energy",)))
    elif case == "sources_unread":
        control._sources = None
    elif case == "dc_charger":
        charger = hass.config_entries.async_get_entry((controller.config.get("charger_entry_ids") or [])[0])
        hass.config_entries.async_update_entry(charger, data={**charger.data, "current_control": "power"})
    elif case == "car":
        monkeypatch.setattr(type(controller), "charger_allowed_a", lambda self, charger: 6.0)
    _options(hass, site, import_limit_acts=case != "not_said")
    assert control._import_limit_phase_refusal() == why
    cap = control.status()["grid_charge_cap"]
    # A car's last current does not refuse it: the battery adds nothing on the phase the car loads.
    held = case in ("held", "car")
    assert cap["import_limit"]["per_phase"]["holds"] is held and cap["import_limit"]["per_phase"]["why"] == why
    assert cap["import_limit"]["holds"] is held
    assert (cap["rule"] == "import_limit") is held and (cap["cap_kw"] is None) is held
    if not held:
        assert control._grid_charge_cap_kw(now, control.options()) < gate.MIN_RATE_KW, "today's rule: no charge"
    if case == "car":
        assert cap["import_limit"]["per_phase"]["max_kw"] == 13.16, "3 x (20 - 1) A, the car not counted"
    # The entity the person can fix, named for the refusals that have one (read or not, disabled or not).
    named = {"switch_off": "switch.sigen_plant_independent_phase_power_control",
             "switch_unread": "switch.sigen_plant_independent_phase_power_control",
             "sensor_offline": "sensor.sigen_plant_grid_sensor_status",
             "sensor_unread": "sensor.sigen_plant_grid_sensor_status", "output_unread": "sensor.sigen_inverter_output_type"}
    assert cap["import_limit"]["per_phase"]["entity_id"] == named.get(case)


@pytest.mark.parametrize("case", ["tested", "other_firmware", "firmware_unread", "not_in_grid_charge", "untrusted"])
async def test_the_import_limit_is_trusted_only_where_it_was_shown_to_act(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], case: str
) -> None:
    """Sigenergy's limit was shown to act in its grid charge on V100R001C21SPC117 (owner decision 2026-11-23): on
    another firmware neither rule lifts the cap, and the step shown is the test on that firmware (owner decision 7)."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    _field_tested(monkeypatch)
    trust = commands_module.SIGENERGY_IMPORT_LIMIT_TRUST
    if case in ("not_in_grid_charge", "untrusted"):
        changed = replace(trust, acts_in=frozenset({"hold"})) if case == "not_in_grid_charge" else replace(
            trust, untrusted="a maker's bug")
        controls = tuple(
            replace(c, import_limit_trust=changed) if c.brand == "sigenergy" else c for c in commands_module.CONTROLS
        )
        monkeypatch.setattr(commands_module, "CONTROLS", controls)
    if case == "other_firmware":
        hass.states.async_set(FIRMWARE, "V100R001C21SPC118")
    elif case == "firmware_unread":
        hass.states.async_remove(FIRMWARE)
        _forget_firmware_key(hass_storage, site)
    _per_phase_plant(hass)
    _import_limit(hass, "12.4")
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    now = dt_util.now()
    await control._async_read_sources(now)
    _options(hass, site, import_limit_acts=True)
    trusted = case == "tested"
    assert (control._import_limit_refusal() is None) is trusted
    assert (control._import_limit_phase_refusal() is None) is trusted
    cap = control.status()["grid_charge_cap"]
    assert (cap["rule"] == "import_limit") is trusted and cap["import_limit"]["holds"] is trusted
    if not trusted:
        code = {"other_firmware": "firmware_not_tested", "firmware_unread": "firmware_unread"}.get(case, "not_trusted")
        assert control._import_limit_refusal() == code
        assert control.snapshot()["import_limit_refusal"] == {"total": code, "per_phase": code}
        assert control._grid_charge_cap_kw(now, control.options()) < gate.MIN_RATE_KW, "the cap: no charge"
        assert not control.import_limit_guards()
        if code == "not_trusted":
            # Nothing on this site can make the recipe trust it: the card is told `not_supported`, and the HA-down
            # acceptance is offered as on any plant without the per-phase hold.
            assert cap["import_limit"]["why"] == "not_supported"
            assert cap["import_limit"]["per_phase"]["why"] == "not_supported"
            assert cap["ha_down"]["offered"] is True
        else:
            # Owner decision 7: the step is the import-limit test on this firmware (or reading the firmware), never
            # the HA-down acceptance, and nothing is written by the tap meanwhile.
            assert cap["import_limit"]["why"] == code and cap["import_limit"]["per_phase"]["why"] == code
            assert cap["ha_down"]["offered"] is False
            assert cap["import_limit"]["per_phase"]["set_kw"] is None and control.import_limit_write_kw() is None
            assert await control.async_set_import_limit() == code


@pytest.mark.parametrize("case", ["none", "fixed", "unread"])
async def test_a_plants_own_import_comes_off_the_ha_down_cap(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], case: str
) -> None:
    """A recipe that declares what the plant imports by itself (no shipped one does) has it counted in the cap: a
    fixed figure on each of its phases, and with neither its entity nor a figure read, no grid charge at all."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=25.0)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    now = dt_util.now()
    before = control._grid_charge_cap_kw(now, control.options())
    assert control._own_import_a(commands_module.SIGENERGY_CONTROL) == 0.0
    if case != "none":
        from custom_components.spotnav.battery.adapters import Match  # noqa: PLC0415
        import re  # noqa: PLC0415

        own = commands_module.AutonomousImport(
            kw=2.3 if case == "fixed" else None,
            entity=Match(("number",), re.compile("never_there")) if case == "unread" else None,
        )
        monkeypatch.setattr(commands_module, "CONTROLS", tuple(
            replace(c, autonomous_import=own) if c.brand == "sigenergy" else c for c in commands_module.CONTROLS
        ))
    after = control._grid_charge_cap_kw(now, control.options())
    assert before is not None and after is not None and before > 3.0
    if case == "none":
        assert after == before
    elif case == "fixed":
        phases = control._plant_phases(commands_module.control_for("sigenergy"))
        assert after == pytest.approx(max(before - 2.3, 0.0)) if phases == 3 else after < before
    else:
        assert after == 0.0


async def test_the_shipped_trust_does_not_license_a_chargers_lift_in_the_plants_own_mode(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    _import_limit(hass, "4.0")
    control = await _started(hass, site, controller)
    await control._async_read_sources(dt_util.now())
    _options(hass, site, import_limit_acts=True)
    assert control._import_limit_refusal() is None
    assert control._import_limit_refusal(dc_charger=False, action="self_consume") == "not_trusted"
    assert not control.import_limit_guards()
    _charger_lift_trusted(monkeypatch)
    assert control._import_limit_refusal(dc_charger=False, action="self_consume") is None


def test_every_recipe_with_an_import_limit_says_where_it_was_shown_to_act() -> None:
    sigen = commands_module.SIGENERGY_CONTROL.import_limit_trust
    assert sigen is not None and sigen.acts_in == frozenset({"grid_charge"})
    assert sigen.firmware == frozenset({"V100R001C21SPC117"}) and not sigen.untrusted
    assert all(c.import_limit_trust is not None for c in commands_module.CONTROLS if c.import_limit is not None)
    with pytest.raises(ValueError):
        replace(commands_module.SIGENERGY_CONTROL, import_limit_trust=None)


@pytest.mark.parametrize(("margin", "limit", "held"), [(0.0, "13.8", True), (1.0, "13.8", False), (1.0, "13.1", True),
                                                       (None, "13.8", False)])
async def test_a_limit_held_per_phase_counts_the_site_s_own_safety_margin(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], margin: float | None,
    limit: str, held: bool,
) -> None:
    """The owner's 20 A fuse with his margin of 0 A allows 13.8 kW (the fuse itself, 3 x 20 A x 231 V = 13.86 kW); a
    site with the default 1 A, 13.16 kW. The total rule and the executor keep their own margin."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    _field_tested(monkeypatch)
    _per_phase_plant(hass)
    _import_limit(hass, limit)
    data = {k: v for k, v in site.data.items() if k != "safety_margin_a"}
    hass.config_entries.async_update_entry(site, data=data if margin is None else {**data, "safety_margin_a": margin})
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    _options(hass, site, import_limit_acts=True)
    await control._async_read_sources(dt_util.now())
    cap = control.status()["grid_charge_cap"]
    assert cap["import_limit"]["per_phase"]["holds"] is held, cap
    assert (cap["cap_kw"] is None) is held
    assert cap["import_limit"]["max_kw"] == 4.47, "the total rule keeps the executor's 2 A"


async def test_a_limit_held_per_phase_is_read_again_at_every_look_and_a_running_charge_falls_back_to_the_cap(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=25.0)
    _field_tested(monkeypatch)
    _per_phase_plant(hass)
    _import_limit(hass, "15.0")  # under 3 x 23 A x 231 V = 15.93 kW
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    _options(hass, site, import_limit_acts=True)
    now = await _looks(control, dt_util.now(), 16)
    # Only the live clamp on the measured headroom, as under the total rule.
    assert hass.states.get(CHARGE).state[:4] == "13.2"
    assert not any(row["kind"] == "restricted" for row in control.log)
    assert not any(call[2].get("entity_id") == IMPORT_LIMIT for call in plant.calls), "SpotNav never writes it"
    # Someone turns independent phase power control off in the app: the next looks put the cap back.
    _per_phase_plant(hass, switch="off")
    await _looks(control, now, 3)
    assert hass.states.get(CHARGE).state[:5] == "3.935"
    assert any(row["kind"] == "restricted" and row["reason"] == "grid_charge_cap" for row in control.log)


@pytest.mark.parametrize(("accept", "written"), [(False, "3.935"), (True, "13.2")])
async def test_the_accepted_ha_down_risk_lifts_the_cap_to_the_empty_house_fuse_and_the_live_clamp_stays(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], accept: bool, written: str,
) -> None:
    """Off: the HA-down cap as before (the default 4 kW on one phase leaves 3.935 kW of 25 A). On: the cap is the
    fuse with an empty house, 3 x (25 - 1) A x 231 V, so only the live clamp on the measured headroom bounds the
    charge, as where the plant's own import limit lifts the cap."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=25.0)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    _accept_ha_down(hass, site, accept)
    now = await _looks(control, dt_util.now(), 16)
    assert hass.states.get(CHARGE).state[:len(written)] == written
    assert any(row["kind"] == "restricted" for row in control.log) is not accept
    if not accept:
        return
    assert hass.states.get(MODE).state == "Command Charging (Grid First)"
    # The live clamp is as it was: a phase within the executor's margin of the fuse ends the grid charge at the next
    # looks (the headroom is measured with the charge running; this close, the whole charge is handed back).
    original = BatteryControl.inputs

    def tight(self, now, control_, **kwargs):
        return replace(original(self, now, control_, **kwargs), headroom_a=0.5)

    monkeypatch.setattr(BatteryControl, "inputs", tight)
    await _looks(control, now, 6)
    assert hass.states.get(MODE).state != "Command Charging (Grid First)"


async def test_the_ha_down_acceptance_is_offered_only_where_the_ha_down_cap_binds_and_ignored_under_the_import_limit(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    _field_tested(monkeypatch)
    # An Output Type the per-phase hold does not act with: no safe way past the cap here, so the risk is offered.
    _per_phase_plant(hass, output_type="l1_l2_l3")
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    await control._async_read_sources(dt_util.now())
    cap = control.status()["grid_charge_cap"]
    # A 20 A fuse and nothing learned: the HA-down cap leaves almost nothing, the empty house 3 x 19 A x 231 V.
    assert cap["rule"] == "conservative" and cap["cap_kw"] < gate.MIN_RATE_KW
    assert cap["ha_down"]["offered"] is True and cap["ha_down"]["held_kw"] < gate.MIN_RATE_KW
    assert cap["ha_down"]["empty_house_kw"] == 13.16
    # Accepted: the cap is the empty house's fuse, and the offer stays so it can be turned off.
    _accept_ha_down(hass, site)
    cap = control.status()["grid_charge_cap"]
    assert cap["rule"] == "accepted" and cap["cap_kw"] == 13.16 and cap["ha_down"]["offered"] is True
    assert cap["cap_conservative_kw"] < gate.MIN_RATE_KW, "the HA-down rule's own figure, the acceptance left out"
    # The debug bundle's battery part carries the option and the offer.
    snapshot = control.snapshot()["status"]
    assert snapshot["options"][gate.CONF_ACCEPT_HA_DOWN] is True and snapshot["grid_charge_cap"]["ha_down"]["offered"]
    # Battery control off: no offer (nothing to change).
    _options(hass, site, enabled=False)
    assert control.status()["grid_charge_cap"]["ha_down"]["offered"] is False
    _options(hass, site, enabled=True)
    # The per-phase hold is a way here (L1/L2/L3/N): the risk is not offered, before the limit is set or said to act
    # (an acceptance already given still shows on the card, which draws an accepted one whatever the offer says).
    _per_phase_plant(hass)
    _accept_ha_down(hass, site, False)
    assert control.status()["grid_charge_cap"]["ha_down"]["offered"] is False
    # The plant's own limit held per phase guards the fuse: no cap of this kind, the acceptance ignored, no offer.
    _import_limit(hass, "12.4")
    _options(hass, site, import_limit_acts=True)
    cap = control.status()["grid_charge_cap"]
    assert cap["rule"] == "import_limit" and cap["cap_kw"] is None and cap["ha_down"]["offered"] is False
    assert control._grid_charge_cap_kw(dt_util.now(), control.options()) is None


@pytest.mark.parametrize("flag", ["slow", "fixed_charge"])
async def test_the_ha_down_acceptance_lifts_nothing_for_a_charge_spotnav_cannot_lower_within_seconds(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], flag: str
) -> None:
    """A slow control or one whose charge the plant sets (Tesla: a cloud, 30-minute blocks): the live clamp cannot
    lower it, so the HA-down cap stays whatever the site accepted, and nothing is offered."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    _accept_ha_down(hass, site)
    now = dt_util.now()
    assert round(control._grid_charge_cap_kw(now, control.options()), 2) == 13.16
    unlowerable = replace(commands_module.SIGENERGY_CONTROL, **{flag: True})
    monkeypatch.setattr(
        commands_module, "CONTROLS",
        tuple(unlowerable if c is commands_module.SIGENERGY_CONTROL else c for c in commands_module.CONTROLS),
    )
    assert control._grid_charge_cap_kw(now, control.options()) < gate.MIN_RATE_KW
    assert control._phase_caps_kw(now) == control._phase_caps_kw(now, accept=False)
    cap = control.status()["grid_charge_cap"]
    assert cap["cap_kw"] < gate.MIN_RATE_KW and cap["ha_down"]["offered"] is False
    assert cap["rule"] == "conservative", "not said to be accepted where it lifts nothing"


async def test_an_accepted_test_action_charges_at_the_test_power_unless_one_is_given(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = await _started(hass, site, controller)
    await control.async_update_options({gate.CONF_ACCEPT_HA_DOWN: True})
    assert control.options().accept_ha_down
    answer = await control.async_trial("grid_charge", None, 5, force=True)
    assert answer["trial"]["rate_kw"] == TEST_CHARGE_KW
    await control.async_trial("stop", None, 1, force=True)
    answer = await control.async_trial("grid_charge", 4.0, 5, force=True)
    assert answer["trial"]["rate_kw"] == 4.0, "a power given is used, within the accepted cap"


@pytest.mark.parametrize("change", ["fuse", "brand"])
async def test_the_ha_down_acceptance_is_cleared_once_the_main_fuse_or_the_battery_changes(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], change: str
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = await _started(hass, site, controller)
    await control.async_update_options({gate.CONF_ACCEPT_HA_DOWN: True})
    assert site.data[gate.CONF_ACCEPT_HA_DOWN_SETUP] == {"main_fuse_a": 20.0, "brand": "sigenergy"}
    now = await _looks(control, dt_util.now(), 2)
    assert control.options().accept_ha_down, "the same setup: kept"
    if change == "fuse":
        controller.config[CONF_MAIN_FUSE_A] = 25.0
    else:
        hass.config_entries.async_update_entry(site, data={
            **site.data, gate.CONF_ACCEPT_HA_DOWN_SETUP: {"main_fuse_a": 20.0, "brand": "victron"}})
    assert control.options().accept_ha_down is False, "counts as off at once"
    await _looks(control, now, 1)
    assert site.data[gate.CONF_ACCEPT_HA_DOWN] is False and gate.CONF_ACCEPT_HA_DOWN_SETUP not in site.data
    assert any(row["kind"] == "ha_down_cleared" for row in control.log)


def test_the_acceptance_holds_only_for_the_setup_it_was_given_for() -> None:
    given = gate.ha_down_setup(20.0, "sigenergy")
    assert gate.ha_down_setup_state(given, 20.0, "sigenergy") == "same"
    assert gate.ha_down_setup_state(given, 25.0, "sigenergy") == "changed"
    assert gate.ha_down_setup_state(given, 20.0, "victron") == "changed"
    assert gate.ha_down_setup_state(given, 20.0, None) == "unknown"
    assert gate.ha_down_setup_state(gate.ha_down_setup(20.0, None), 20.0, "sigenergy") == "unknown"
    assert gate.ha_down_setup_state(None, 20.0, "sigenergy") == "changed", "none stored: never accepted for this one"


async def test_the_ha_down_acceptance_is_not_offered_where_the_house_leaves_the_charge_its_room(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """A 63 A fuse: the HA-down cap with the house at its peak is already above the battery's rated charge."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=63.0)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    block = control.status()["grid_charge_cap"]["ha_down"]
    assert block["offered"] is False and block["held_kw"] is not None and block["held_kw"] > 13.0


async def test_a_standing_boost_or_raise_counts_where_the_import_limit_lifts_a_charger(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """What SpotNav itself leaves standing in the house if Home Assistant stops (a boost it started, a raise held)
    counts against the plant's import limit as the chargers' last currents do, in the guard and in its status."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    _charger_lift_trusted(monkeypatch)
    control = await _started(hass, site, controller, plan_source=lambda _now: None)
    await control._async_read_sources(dt_util.now())
    charger = (controller.config.get("charger_entry_ids") or [])[0]
    _options(hass, site, import_limit_acts=True)
    _import_limit(hass, "4.4")
    assert control.import_limit_guards(without_charger=charger) is True
    status = control.status()["grid_charge_cap"]["import_limit"]
    assert status["holds"] is True
    monkeypatch.setattr(BatteryControl, "_heat_standing_a", lambda self: 30.0)
    assert control.import_limit_guards(without_charger=charger) is False
    standing = control.status()["grid_charge_cap"]["import_limit"]
    assert standing["holds"] is False and (standing["max_kw"] or 0.0) < (status["max_kw"] or 0.0)


async def test_no_grid_charge_where_the_cap_leaves_too_little(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    await _looks(control, dt_util.now(), 6)
    # Held instead (the battery is not handed back to cover the house in the hour the plan charges it): no charge.
    assert control.executor.state.action == "hold"
    assert all(call[2].get("value") in (0, 0.0) for call in plant.calls if call[0] == "number")
    assert [row["reason"] for row in control.log if row["kind"] == "restricted"] == ["grid_charge_cap"]
    # Only the plan's own slot is held so: a slot given by a test or the verification is handed back as before.
    now, own = dt_util.now(), control.executor.control
    assert control.inputs(now, own, slot=("grid_charge", 2.0, None)).action == "self_consume"
    planned = control.inputs(now, own, slot=("grid_charge", 2.0, None), plan=True)
    assert planned.action == "hold" and planned.hold_fallback is True, "the plan's charge held under the cap"
    # A hold the plan gave as one is no held charge; one the plan's cap made (`_control_slot`) is.
    control._plan_charge_held = False
    assert control.inputs(now, own, slot=("hold", 0.0, None), plan=True).hold_fallback is False
    control._plan_charge_held = True
    assert control.inputs(now, own, slot=("hold", 0.0, None), plan=True).hold_fallback is True
    assert control.inputs(now, own, slot=("hold", 0.0, None)).hold_fallback is False
    control._plan_charge_held = False
    # With room under the cap the plan's charge runs, and the executor may hold it if the live room is short.
    monkeypatch.setattr(BatteryControl, "_charge_limits", lambda self, now, options, **_kw: (3.0, None))
    planned = control.inputs(now, own, slot=("grid_charge", 2.0, None), plan=True)
    assert planned.action == "grid_charge" and planned.hold_fallback is True
    assert control.inputs(now, own, slot=("grid_charge", 2.0, None)).hold_fallback is False


async def test_a_discharge_to_the_grid_keeps_the_sun_s_export_and_its_own_under_the_fuse_on_each_phase(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=25.0)
    export = {"a": [15.0, 3.0, 3.0]}
    monkeypatch.setattr(BatteryControl, "_phase_export_a", lambda self, volts: export["a"])
    control = await _started(hass, site, controller, plan_source=lambda _now: ("export_discharge", 20.0, None))
    _mode(hass, site, "max_profit")
    await _looks(control, dt_util.now(), 6)
    # 25 A less the 2 A margin less the sun's 15 A on L1 leaves 8 A a phase: 5.543 kW balanced.
    volts = 400.0 / 3 ** 0.5
    assert float(hass.states.get(DISCHARGE).state) == pytest.approx(8.0 * 3 * volts / 1000, abs=0.002)
    assert [row["reason"] for row in control.log if row["kind"] == "restricted"] == ["export_fuse_cap"]
    # The sun's export near the fuse: no discharge to the grid; a phase not known: none either.
    # (The fake battery discharges 2 kW, 2.9 A a phase, of the export it is told to.)
    export["a"] = [26.0, 3.0, 3.0]
    await _looks(control, dt_util.now() + timedelta(minutes=5), 6)
    assert hass.states.get(SWITCH).state == "off"
    export["a"] = None
    assert control._export_cap_kw() == 0.0


async def test_the_check_leaves_the_charge_mode_for_later_where_the_cap_leaves_no_grid_charge(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = BatteryControl(hass, controller, plan_source=lambda _now: None)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=False)
    await _looks(control, dt_util.now(), 400)
    report = control.report()
    assert report["modes"]["charge"]["outcome"] == "not_judgeable:grid_charge_cap"
    assert gate.report_status(report) == "passed" and "grid_charge" not in control.allowed()
    assert not any(call[2].get("option") == "Command Charging (Grid First)" for call in plant.calls), "no grid charge"


async def test_the_chargers_last_currents_count_against_the_grid_charge_cap(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=40.0)
    control = BatteryControl(hass, controller)
    control.facts = control._read_facts()
    # The charger's last current: what load balancing wrote, else what SpotNav asked; 16 A when neither is known.
    charger = (controller.config.get("charger_entry_ids") or [])[0]
    monkeypatch.setattr(type(controller), "charger_allowed_a", _CHARGER_ALLOWED_A)
    assert controller.charger_allowed_a(charger) is None and control._cars_allowed_a() == 16.0
    monkeypatch.setattr(type(controller), "charger_allowed_a", lambda self, entry_id: 10.0)
    assert control._cars_allowed_a() == 10.0
    volts = 400.0 / 3 ** 0.5
    # The house before its peaks are learned on 40 A: 5.6 kW on one phase (`gate.house_peak_default_kw`).
    assert control._grid_charge_cap_kw(dt_util.now(), control.options()) == pytest.approx(
        (40.0 - 2.0 - 10.0 - 5600.0 / volts) * 3 * volts / 1000
    )


async def test_every_ha_down_rule_takes_the_same_measured_house_hour(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """A week of the site's measured hours (`SiteDemand.house_hour_peak_kw`) lowers the house's peak before learning
    (`gate.house_peak_default_kw`) alike in the balanced cap, the caps per phase, the import limit's guard and its
    status: each is given the same figure, read once an hour."""
    from custom_components.spotnav.planning.demand_charge import HourMean  # noqa: PLC0415

    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=25.0)
    _charger_lift_trusted(monkeypatch)
    # A limit above what guards the fuse either way: every rule is reckoned, none lifts the cap.
    _import_limit(hass, "13.0")
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    _options(hass, site, import_limit_acts=True)
    now = dt_util.now()
    await control._async_read_sources(now)
    volts = 400.0 / 3 ** 0.5
    seen: list[tuple[str, Any]] = []
    for name in ("grid_charge_cap_kw", "grid_charge_phase_caps_kw", "import_limit_max_kw", "import_limit_holds"):
        original = getattr(gate, name)

        def spy(*args: Any, _name: str = name, _original: Any = original, **kwargs: Any) -> Any:
            seen.append((_name, kwargs.get("house_hour_peak_kw", "missing")))
            return _original(*args, **kwargs)

        monkeypatch.setattr(gate, name, spy)
    # Fewer than a week of hours: nothing measured, the fuse's 4 kW on 25 A.
    start = now.replace(minute=0, second=0, microsecond=0) - timedelta(days=8)
    hours = [HourMean(start=start + timedelta(hours=i), kw=1.0, house_kw=1.0) for i in range(gate.HOUSE_PEAK_MIN_HOURS)]
    hours[50] = HourMean(start=hours[50].start, kw=1.5, house_kw=1.5)
    controller.demand.tracker.hours = hours[:-1]
    four = control._grid_charge_cap_kw(now, control.options())
    assert four == pytest.approx((25.0 - 2.0 - 4000.0 / volts) * 3 * volts / 1000)
    # A week of them, the highest 1.5 kW: 3 kW on one phase (read again in the next hour).
    controller.demand.tracker.hours = hours
    later = now + timedelta(hours=1)
    seen.clear()
    cap = control._grid_charge_cap_kw(later, control.options())
    phases = control._phase_caps_kw(later)
    control.import_limit_guards()
    control.status()
    assert cap == pytest.approx((25.0 - 2.0 - 3000.0 / volts) * 3 * volts / 1000)
    assert phases == pytest.approx(((25.0 - 2.0 - 3000.0 / volts) * volts / 1000,) * 3)
    assert {name for name, _value in seen} == {
        "grid_charge_cap_kw", "grid_charge_phase_caps_kw", "import_limit_max_kw", "import_limit_holds",
    }
    assert {value for _name, value in seen} == {1.5}, seen
    status = control.status()["grid_charge_cap"]
    assert status["import_limit"]["max_kw"] == round((3 * 23.0 - 2 * 3000.0 / volts) * volts / 1000, 2)


async def test_the_learned_per_phase_house_peaks_replace_the_one_phase_rule_after_two_weeks(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    from custom_components.spotnav.site.phase_peaks import (
        EXTRA_MARGIN_A, HISTORY_DAY_WEIGHT, MARGIN_A, MIN_READY_DAYS, READY_DAYS, SPREAD_HOURS, HourMark,
    )

    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = BatteryControl(hass, controller)
    control.facts = control._read_facts()
    now = dt_util.now()
    volts = 400.0 / 3 ** 0.5
    # Nothing learned yet: 4 kW on one phase leaves no grid charge worth running on 20 A.
    assert control._grid_charge_cap_kw(now, control.options()) < gate.MIN_RATE_KW
    cap = control.status()["grid_charge_cap"]
    assert cap["rule"] == "conservative" and cap["cap_kw"] < gate.MIN_RATE_KW and cap["main_fuse_a"] == 20.0
    assert cap["learned"]["ready"] is False and cap["learned"]["days_left"] == READY_DAYS
    # The house card's status line: the learning holds the grid charge back once grid charging is allowed.
    assert control.learning_hold(now) is None
    monkeypatch.setattr(BatteryControl, "allowed", lambda self, options=None: frozenset({"grid_charge"}))
    # The days left are those to the first usable days: the cap changes then.
    assert control.learning_hold(now) == {"what": "phase_peaks", "days_left": MIN_READY_DAYS, "cap_kw": 0.0}
    # Counted hours, L3 at most 9 A: the first usable days, read back from the recorder's history.
    hour = int(now.timestamp() // 3600)
    marks = controller.phase_peaks.peaks.hours

    def keep(days: range, *, backfilled: bool = False) -> None:
        # Each of the days before today, its counted minutes spread over twelve of its clock hours.
        for day in days:
            for offset in range(SPREAD_HOURS):
                marks[(hour // 24 - 1 - day) * 24 + offset] = HourMark(
                    house_a=(5.0, 3.0, 9.0), minutes=30, total_all=17.0, total_counted=17.0, backfilled=backfilled
                )

    conservative = cap["cap_kw"]
    keep(range(MIN_READY_DAYS - 1), backfilled=True)
    assert control.status()["grid_charge_cap"]["rule"] == "conservative"
    keep(range(MIN_READY_DAYS), backfilled=True)
    expected = (20.0 - 2.0 - (9.0 + MARGIN_A)) * 3 * volts / 1000
    growing = (20.0 - 2.0 - (9.0 + MARGIN_A + EXTRA_MARGIN_A)) * 3 * volts / 1000
    assert control._grid_charge_cap_kw(now, control.options()) == pytest.approx(growing)
    cap = control.status()["grid_charge_cap"]
    assert cap["rule"] == "learning" and cap["cap_kw"] == pytest.approx(growing, abs=0.01)
    # What it would be without the learning, and once it is done.
    assert cap["cap_conservative_kw"] == conservative and cap["cap_learned_kw"] == pytest.approx(expected, abs=0.01)
    assert cap["learned"]["extra_margin_a"] == EXTRA_MARGIN_A and cap["learned"]["usable"] is True
    assert cap["learned"]["days_from_history"] == MIN_READY_DAYS
    assert cap["learned"]["hours_from_history"] == MIN_READY_DAYS * SPREAD_HOURS
    assert cap["learned"]["days_spread"] == MIN_READY_DAYS and cap["learned"]["days_from_history_dropped"] == 0
    # The house card says so while the cap is below the battery's rating.
    assert control.learning_hold(now) == {
        # The days read back weigh half toward the end of the learning.
        "what": "phase_peaks", "days_left": math.ceil(READY_DAYS - MIN_READY_DAYS * HISTORY_DAY_WEIGHT),
        "cap_kw": pytest.approx(growing, abs=0.01),
    }
    # A house so near the fuse that the further margin costs nothing holds nothing back by its learning.
    kept = dict(marks)
    for mark in marks.values():
        mark.house_a = (5.0, 3.0, 17.0)
    cap = control.status()["grid_charge_cap"]
    assert cap["rule"] == "learning" and cap["cap_kw"] == 0.0 == cap["cap_learned_kw"]
    assert control.learning_hold(now) is None
    for mark in kept.values():
        mark.house_a = (5.0, 3.0, 9.0)
    # Two weeks in all, the later days sampled live: not done yet, the days read back weighing half.
    keep(range(MIN_READY_DAYS, READY_DAYS))
    cap = control.status()["grid_charge_cap"]
    assert cap["rule"] == "learning" and cap["learned"]["days_left"] == math.ceil(MIN_READY_DAYS * HISTORY_DAY_WEIGHT)
    live_days = math.ceil(READY_DAYS - MIN_READY_DAYS * HISTORY_DAY_WEIGHT)
    keep(range(MIN_READY_DAYS, MIN_READY_DAYS + live_days))
    assert control._grid_charge_cap_kw(now, control.options()) == pytest.approx(expected)
    cap = control.status()["grid_charge_cap"]
    assert cap["rule"] == "learned" and cap["cap_kw"] == pytest.approx(expected, abs=0.01)
    assert cap["cap_learned_kw"] == cap["cap_kw"] and cap["learned"]["extra_margin_a"] == 0.0
    assert cap["learned"]["days_from_history"] == MIN_READY_DAYS
    assert cap["learned"]["peaks_a"] == {"L1": 5.0 + MARGIN_A, "L2": 3.0 + MARGIN_A, "L3": 9.0 + MARGIN_A}
    assert control.snapshot()["status"]["grid_charge_cap"]["learned"]["days_counted"] == MIN_READY_DAYS + live_days
    assert control.learning_hold(now) is None


async def test_the_site_samples_its_house_per_phase_without_raising(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    start = dt_util.utcnow().timestamp()
    for second in range(0, 240, 10):
        controller.phase_peaks.sample(controller, start + second)
    assert not controller.phase_peaks._failed


async def test_selling_from_the_battery_is_off_in_self_consumption(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    _mode(hass, site, "self_consumption")
    control = await _started(hass, site, controller, plan_source=lambda _now: ("export_discharge", 4.0, None))
    now = await _looks(control, dt_util.now(), 4)
    assert plant.calls == []
    assert [row["reason"] for row in control.log if row["kind"] == "restricted"] == ["not_verified:export_discharge"]
    _mode(hass, site, "balanced")
    await _looks(control, now, 6)
    assert hass.states.get(MODE).state == "Command Discharging (PV First)" and hass.states.get(DISCHARGE).state == "4"


# --- the site's wiring ------------------------------------------------------------------------------------------------


async def test_the_site_starts_its_battery_control_in_the_background_and_unload_hands_back_first(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, own=True)
    control = controller.battery_control
    await hass.async_block_till_done()
    assert control._started and control._timer_cancel is not None
    assert controller.battery_shadow.spotnav_acting() is False
    control._plan_source = lambda _now: ("grid_charge", 3.0, None)
    _on(hass, site, control)
    await _looks(control, dt_util.now(), 6)
    assert hass.states.get(MODE).state == "Command Charging (Grid First)"
    # SpotNav's own grid charge is no one else's: the outside-control watch is told.
    assert controller.battery_shadow.spotnav_acting() is True
    seen: dict[str, str] = {}
    shadow_shutdown = controller.battery_shadow.async_shutdown

    async def shutdown() -> None:
        seen["switch"] = hass.states.get(SWITCH).state
        await shadow_shutdown()

    monkeypatch.setattr(controller.battery_shadow, "async_shutdown", shutdown)
    assert await hass.config_entries.async_unload(site.entry_id)
    assert seen == {"switch": "off"}, "the battery was handed back before the rest of the site shut down"
    assert hass.states.get(CHARGE).state == "20.6"


async def test_the_plant_s_changes_count_as_spotnav_s_own_for_a_while_after_a_hand_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    controller.battery_shadow.spotnav_acting = control.acting
    await _looks(control, dt_util.now(), 6)
    assert controller.battery_shadow.spotnav_acting()
    await control.async_stop()
    assert control.executor.state.phase == "idle"
    # The work-mode sensor may show the hand-back a poll late: still SpotNav's own.
    assert controller.battery_shadow.spotnav_acting()
    released = control.executor.state.released_at
    later = released + timedelta(seconds=control_module.ACTING_GRACE_S + 1)
    monkeypatch.setattr(dt_util, "now", lambda: later)
    assert not controller.battery_shadow.spotnav_acting()


async def test_home_assistant_s_stop_saves_the_sessions_first_and_bounds_the_batteries_hand_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    import custom_components.spotnav as integration  # noqa: PLC0415
    from custom_components.spotnav.runtime import charger_data  # noqa: PLC0415

    site, controller, plant = await _site(hass, monkeypatch, hass_storage, own=True)
    await hass.async_block_till_done()
    order: list[str] = []
    chargers = [data for entry in hass.config_entries.async_entries("spotnav")
                if (data := charger_data(hass, entry.entry_id)) is not None]
    assert chargers
    for data in chargers:
        flush = data.controller.async_flush_session

        async def flushed(flush=flush) -> None:
            order.append("session")
            await flush()

        monkeypatch.setattr(data.controller, "async_flush_session", flushed)

    async def slow_hand_back() -> None:
        # A plant that never answers; the site's own shutdown after it finds the hand-back done.
        order.append("battery")
        if order.count("battery") == 1:
            await asyncio.sleep(3600)

    monkeypatch.setattr(controller.battery_control, "async_shutdown", slow_hand_back)
    monkeypatch.setattr(integration, "SITE_STOP_HAND_BACK_S", 0.05)
    async with asyncio.timeout(5):
        await integration._async_stop(hass)
    first = order.index("battery")
    assert first > 0 and set(order[:first]) == {"session"}, order
    assert controller._closed
    await BatteryControl.async_shutdown(controller.battery_control)


async def test_removing_the_site_hands_a_stored_snapshot_back_before_the_store_goes(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    _export_limit(hass)
    control = await _started(hass, site, controller, plan_source=_hold, sell_source=lambda _now: -12.0)
    await _looks(control, dt_util.now(), 6)
    assert hass.states.get(CHARGE).state == "0" and hass.states.get(EXPORT).state == "0"
    key = store_key(site.entry_id)
    # The unload's hand-back did not finish (the plant did not answer): the snapshots are stored.
    plant.raises = True
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 0.05)
    await BatteryControl.async_remove_stored(hass, site.entry_id, dict(site.data))
    assert key in hass_storage, "kept while the plant could not be handed back"
    assert hass_storage[key]["data"]["state"]["snapshot"]
    plant.raises = False
    await BatteryControl.async_remove_stored(hass, site.entry_id, dict(site.data))
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"
    assert hass.states.get(EXPORT).state == "11.5"
    assert key not in hass_storage


async def test_removing_the_site_is_not_held_by_a_plant_that_never_answers(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    await _looks(control, dt_util.now(), 6)
    assert hass.states.get(CHARGE).state == "0"
    key = store_key(site.entry_id)
    plant.hangs = True
    battery_patch.patch(monkeypatch, "CALL_TIMEOUT_S", 0.05)
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 0.2)
    async with asyncio.timeout(5):
        await BatteryControl.async_remove_stored(hass, site.entry_id, dict(site.data))
    assert hass_storage[key]["data"]["state"]["snapshot"], "kept while the plant could not be handed back"


async def test_after_a_restart_the_restore_runs_before_the_first_look(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active"
    # HA stopped without handing back; the plant's integration loads late after the restart.
    hass.states.async_set(SWITCH, "unavailable", {"restored": True})
    battery_patch.patch(monkeypatch, "STARTUP_LOOK_S", 0.01)
    again = BatteryControl(hass, controller, plan_source=_hold)
    again.async_launch(site)
    await asyncio.sleep(0.05)
    assert not again._started and again._timer_cancel is None, "no look before the restore"
    hass.states.async_set(SWITCH, "on", {})
    for _ in range(50):
        await asyncio.sleep(0.02)
        if again._timer_cancel is not None:
            break
    assert again._started and again._timer_cancel is not None
    assert again.log[0]["reason"] == "restart" and hass.states.get(SWITCH).state == "off"
    await again.async_shutdown()


async def test_a_start_that_raises_is_tried_again_and_hands_the_plant_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active" and hass.states.get(SWITCH).state == "on"
    battery_patch.patch(monkeypatch, "START_RETRY_S", 0.01)
    again = BatteryControl(hass, controller, plan_source=_hold)
    calls = {"n": 0}
    original = BatteryControl._read_facts

    def flaky(self):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("registry not ready")
        return original(self)

    monkeypatch.setattr(BatteryControl, "_read_facts", flaky)
    again.async_launch(site)
    for _ in range(50):
        await asyncio.sleep(0.02)
        if again._timer_cancel is not None:
            break
    assert again._started and again._timer_cancel is not None and calls["n"] >= 2
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"
    await again.async_shutdown()


async def test_an_unload_before_the_start_finished_still_hands_back_what_it_holds(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active"
    # The restore waits for a control that never loads; the site unloads meanwhile.
    hass.states.async_set(MODE, "PCS Remote Control", {"restored": True})
    battery_patch.patch(monkeypatch, "STARTUP_LOOK_S", 0.01)
    again = BatteryControl(hass, controller, plan_source=_hold)
    again.async_launch(site)
    await asyncio.sleep(0.05)
    assert not again._started and again.executor is not None and again.executor.state.holds_snapshot
    await again.async_shutdown()
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"


# --- the owner's test action and settings --------------------------------------------------------------------------


async def test_the_test_action_ends_by_itself_and_hands_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=lambda _now: None)
    await control.async_trial("grid_charge", 3.0, 2, force=False)
    now = await _looks(control, dt_util.now() + timedelta(seconds=10), 4)
    assert hass.states.get(MODE).state == "Command Charging (Grid First)" and hass.states.get(CHARGE).state == "3"
    await _looks(control, now + timedelta(minutes=3), 6)
    assert control.trial is None and hass.states.get(SWITCH).state == "off"
    assert any(row["kind"] == "trial_ended" for row in control.log)


@pytest.mark.parametrize(
    "start", ["2027-10-30 00:57:00+00:00", "2027-10-31 00:57:00+00:00", "2027-03-28 00:57:00+00:00"],
    ids=["an_ordinary_night", "autumn", "spring"],
)
async def test_a_test_action_lasts_its_real_minutes_over_a_change_of_the_local_hour(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], freezer: Any, start: str
) -> None:
    # Five minutes asked for, three minutes before the hour changes (01:00 UTC).
    await hass.config.async_set_time_zone("Europe/Stockholm")
    freezer.move_to(start)
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=lambda _now: None)
    await control.async_trial("grid_charge", 3.0, 5, force=False)
    began = dt_util.utcnow()
    assert control.trial is not None and control.trial.until - began == timedelta(minutes=5)
    for minute, running in ((1, True), (4, True), (6, False)):
        freezer.move_to(began + timedelta(minutes=minute))
        await _looks(control, dt_util.now(), 4)
        assert (control.trial is not None) is running, f"{minute} real minutes after its start"
    assert hass.states.get(SWITCH).state == "off"


async def test_the_test_action_s_grid_charge_follows_the_cap_at_each_look_and_its_power_the_rating(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=lambda _now: None)
    _mode(hass, site, "max_profit")
    await control.async_trial("grid_charge", 3.0, 30, force=False)
    now = await _looks(control, dt_util.now() + timedelta(seconds=10), 4)
    assert hass.states.get(MODE).state == "Command Charging (Grid First)" and hass.states.get(CHARGE).state == "3"
    # A car starts at 5 A: the cap leaves no grid charge, and the test action stops charging.
    monkeypatch.setattr(type(controller), "charger_allowed_a", lambda self, charger: 5.0)
    await _looks(control, now, 6)
    assert control.trial is not None and hass.states.get(SWITCH).state == "off"
    await control.async_trial("stop", None, 1, force=False)
    # The power asked for is bounded by the battery's own rating.
    rating = control.facts.max_discharge_kw
    assert rating is not None
    answer = await control.async_trial("export_discharge", rating + 30.0, 5, force=False)
    assert answer["trial"]["rate_kw"] == pytest.approx(rating)


async def test_the_test_action_is_refused_while_the_opt_in_is_off_even_forced(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller)
    await control.async_start()
    # Sigenergy is field-tested: shadow only is off by default; everything else is the default options.
    assert control.options() == replace(gate.Options(), shadow_only=False)
    with pytest.raises(TrialRefused) as refused:
        await control.async_trial("grid_charge", 6.0, 5, force=True)
    assert refused.value.code == "not_enabled"
    _options(hass, site, shadow_only=False)
    with pytest.raises(TrialRefused) as refused:
        await control.async_trial("hold", None, 5, force=False)
    assert refused.value.code == "not_enabled"
    await _looks(control, dt_util.now() + timedelta(seconds=10), 4)
    assert plant.calls == [] and control.trial is None


async def test_the_test_action_waits_for_hold_and_normal_to_pass_unless_forced(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller, plan_source=lambda _now: None)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=False)
    control._enabled_seen = True
    monkeypatch.setattr(BatteryControl, "_async_maybe_verify", lambda self, now, options: asyncio.sleep(0))
    assert control.state() == "waiting"
    with pytest.raises(TrialRefused) as refused:
        await control.async_trial("grid_charge", 6.0, 5, force=False)
    assert refused.value.code == "not_verified" and plant.calls == []
    # Forced: the owner's on-site test runs before the verification.
    await control.async_trial("hold", None, 5, force=True)
    await _looks(control, dt_util.now() + timedelta(seconds=10), 4)
    assert hass.states.get(CHARGE).state == "0"


async def test_a_forced_test_action_ends_and_hands_back_when_the_opt_in_is_turned_off(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller)
    await control.async_start()
    _options(hass, site, enabled=True)  # shadow only stays on
    await control.async_trial("hold", None, 60, force=True)
    await _looks(control, dt_util.now() + timedelta(seconds=10), 4)
    assert hass.states.get(CHARGE).state == "0"
    await control.async_update_options({gate.CONF_ENABLED: False})
    assert control.trial is None
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"
    plant.calls.clear()
    await _looks(control, dt_util.now() + timedelta(seconds=60), 4)
    assert plant.calls == []


async def test_a_forced_test_action_ends_at_the_next_look_when_the_opt_in_goes_off_elsewhere(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller)
    await control.async_start()
    _options(hass, site, enabled=True)
    await control.async_trial("hold", None, 60, force=True)
    await _looks(control, dt_util.now() + timedelta(seconds=10), 4)
    _options(hass, site, enabled=False)  # the entry written by another path
    await _looks(control, dt_util.now() + timedelta(seconds=60), 4)
    assert control.trial is None and hass.states.get(SWITCH).state == "off"
    assert any(row["kind"] == "trial_ended" for row in control.log)


async def test_back_to_shadow_only_hands_the_plant_back_and_a_write_that_is_no_restore_is_refused(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    await _looks(control, dt_util.now(), 6)
    assert hass.states.get(CHARGE).state == "0"
    await control.async_update_options({gate.CONF_SHADOW_ONLY: True})
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"
    assert control.state() == "shadow_only" and control.executor.state.phase == "idle"
    # The last guard: a write that is not a hand-back is refused when the caller's gate does not allow it.
    op = control_module.Op("discharge_limit", "number", DISCHARGE, 0.0)
    plant.calls.clear()
    assert await control._async_write(op, control.executor, allowed=False) == "refused"
    assert plant.calls == [] and control.log[-1]["kind"] == "refused"


async def test_the_battery_yields_to_a_held_car_unless_the_car_s_departure_has_room(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    monkeypatch.setattr(type(controller), "load_balancing_limit", lambda self, charger: (8.0, "house"))
    room = {"value": False}
    monkeypatch.setattr(BatteryControl, "_held_cars_have_room", lambda self, now, held: room["value"])
    inputs = control.inputs(dt_util.now(), control.executor.control if control.executor else control._executor().control)
    assert inputs.car_held and inputs.car_first, "car first: the battery's grid charge gives way"
    room["value"] = True
    inputs = control.inputs(dt_util.now(), control.executor.control)
    assert inputs.car_held and not inputs.car_first, "a car whose departure has room backs off first"


@pytest.mark.parametrize(
    ("departure_h", "windows_h", "behind_kwh", "room"),
    [
        # 22 kWh planned in two hours at 11 kW, ten hours to go: room to spare.
        (10.0, (1.0, 3.0), 0.0, True),
        # 27.5 kWh due within three hours: no room.
        (3.0, (0.0, 2.5), 0.0, False),
        # One hour planned (11 kWh) five hours out has room, unless the running window is 30 kWh behind already.
        (5.0, (1.0, 2.0), 0.0, True),
        (5.0, (1.0, 2.0), 30.0, False),
    ],
)
async def test_a_held_car_has_room_by_its_remaining_need_against_the_time_to_its_departure(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], departure_h: float,
    windows_h: tuple[float, float], behind_kwh: float, room: bool,
) -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from custom_components.spotnav import runtime  # noqa: PLC0415

    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller)
    now = dt_util.now()
    start, end = (now + timedelta(hours=windows_h[0]), now + timedelta(hours=windows_h[1]))
    plan = SimpleNamespace(
        departure=(now + timedelta(hours=departure_h)).isoformat(), auto_owned=True, windows=[(start, end)],
        energy_kwh=11.0 * (windows_h[1] - windows_h[0]), power_kw=11.0, phases=3, amps=16,
    )
    monkeypatch.setattr(runtime, "controller_for", lambda _hass, _entry_id: SimpleNamespace(plan=plan))
    monkeypatch.setattr(
        runtime, "preview_for", lambda _hass, _entry_id: SimpleNamespace(import_target_shortfall_kwh=lambda: behind_kwh)
    )
    assert control._held_cars_have_room(now, ["charger"]) is room
    assert control._held_cars_have_room(now, []) is False



async def test_control_runs_the_hold_variant_the_verification_passed_and_a_restart_hands_it_back_mode_first(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    key = control.firmware_key()
    control.reports[key]["modes"]["hold"] |= {
        "variant": "pv_first",
        "variants": [{"variant": "msc_no_discharge", "outcome": "ignored"}, {"variant": "pv_first", "outcome": "obeyed"}],
    }
    now = dt_util.now()
    for index in range(6):
        await control.async_tick(now + timedelta(seconds=10 * index))
    calls = [(data.get("value"), data.get("option")) for _domain, service, data in plant.calls if service != "turn_on"]
    # The charge limit at 0, then mode 4.
    assert calls == [(0.0, None), (None, "Command Charging (PV First)")]
    assert plant.calls[0][2]["entity_id"] == CHARGE and hass.states.get(DISCHARGE).state == "23.04"
    assert control.executor.state.variant == "pv_first"

    again = BatteryControl(hass, controller, plan_source=_hold)
    plant.calls.clear()
    await again.async_start()
    # The mode first (back to Maximum Self Consumption), then Remote EMS off.
    assert plant.calls[0][2].get("option") == "Maximum Self Consumption"
    assert hass.states.get(SWITCH).state == "off" and again.executor.state.phase == "idle"


async def _forced_hold_site(hass, monkeypatch, hass_storage, variants):
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller, plan_source=lambda _now: None)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=False)
    control._enabled_seen = True
    monkeypatch.setattr(BatteryControl, "_async_maybe_verify", lambda self, now, options: asyncio.sleep(0))
    if variants is not None:
        control.reports[control.firmware_key()] = {"modes": {"hold": {
            "outcome": variants[-1]["outcome"], "variant": variants[-1]["variant"], "variants": variants,
        }}}
    return control, plant


async def test_a_forced_test_hold_runs_the_first_variant_not_recorded_as_failed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    control, _plant = await _forced_hold_site(
        hass, monkeypatch, hass_storage, [{"variant": "msc_no_discharge", "outcome": "ignored"}]
    )
    await control.async_trial("hold", None, 5, force=True)
    await _looks(control, dt_util.now() + timedelta(seconds=10), 4)
    assert control.executor.control.variant == "pv_first"
    assert hass.states.get(MODE).state == "Command Charging (PV First)" and hass.states.get(CHARGE).state == "0"
    assert hass.states.get(DISCHARGE).state == "23.04"


async def test_a_forced_test_hold_is_refused_when_every_variant_failed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    control, plant = await _forced_hold_site(hass, monkeypatch, hass_storage, [
        {"variant": "msc_no_discharge", "outcome": "ignored"},
        {"variant": "pv_first", "outcome": "aborted:not_obeyed:hold:charging"},
    ])
    with pytest.raises(TrialRefused) as refused:
        await control.async_trial("hold", None, 5, force=True)
    assert refused.value.code == "hold_variants_failed" and plant.calls == []
    # Another test action still runs.
    await control.async_trial("grid_charge", 2.0, 5, force=True)
    assert control.trial is not None


async def test_a_report_that_passed_a_hold_the_recipe_no_longer_has_checks_the_recipe_s_hold_again(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    # A report stored before Sigenergy's hold became PV First only (2026-11-23): its passed Maximum Self Consumption
    # hold is never written again, and counts for nothing: the routine checks PV First before control holds.
    control, _plant = await _forced_hold_site(
        hass, monkeypatch, hass_storage, [{"variant": "msc_no_discharge", "outcome": "obeyed"}]
    )
    stored = control.reports[control.firmware_key()]
    stored["modes"]["normal"] = {"mode": "normal", "outcome": "restored"}
    # The owner's plant ran its routine often (per phase, expiry): out of attempts, last run just now.
    stored |= {"attempts": gate.MAX_ATTEMPTS, "last_run_at": dt_util.now().isoformat()}
    assert control.hold_variant() == "pv_first"
    report = control.report()
    assert report is not None and gate.report_status(report) == "pending" and control.state() == "waiting"
    assert "hold" in gate.modes_to_run(report) and gate.needs_run(report)
    # A check to run again at the next suitable moment, never one that failed or waits out a gap.
    assert report["attempts"] == 0 and "last_run_at" not in report
    assert report["modes"]["hold"]["variants"] == [{"variant": "msc_no_discharge", "outcome": "obeyed"}]
    # The routine's pass of PV First makes control run again.
    report["modes"]["hold"] |= {"outcome": "obeyed", "variant": "pv_first"}
    assert control.state() == "on"
    # A forced test action holds as PV First meanwhile.
    await control.async_trial("hold", None, 5, force=True)
    await _looks(control, dt_util.now() + timedelta(seconds=10), 4)
    assert control.executor.control.variant == "pv_first"
    assert hass.states.get(CHARGE).state == "0" and hass.states.get(MODE).state == "Command Charging (PV First)"
    assert hass.states.get(DISCHARGE).state == "23.04"


async def test_the_shadow_shows_the_hold_variant_the_verification_passed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller, plan_source=_hold)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=True)
    _passed(control)
    control.reports[control.firmware_key()]["modes"]["hold"] |= {
        "variant": "pv_first",
        "variants": [{"variant": "msc_no_discharge", "outcome": "ignored"}, {"variant": "pv_first", "outcome": "obeyed"}],
    }
    assert control.hold_variant() == "pv_first" and controller.battery_shadow.hold_variant() == "pv_first"
    now = dt_util.now()
    for index in range(3):
        await control.async_look(now + timedelta(seconds=10 * index))
    assert plant.calls == []
    would = [row for row in control.log if row["kind"] == "would_do"]
    assert [(write["role"], write["value"]) for write in would[0]["writes"]] == [
        ("charge_limit", 0.0), ("remote_ems", True), ("control_mode", "Command Charging (PV First)")
    ]
    assert controller.battery_shadow.inputs(now).variant == "pv_first"


async def test_a_stored_allow_sell_becomes_the_max_profit_mode_once_and_a_chosen_mode_is_left_alone(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    _options(hass, site, allow_sell=True)
    assert gate.CONF_MODE not in site.data
    control = BatteryControl(hass, controller, plan_source=_hold)
    await control.async_start()
    assert site.data[gate.CONF_MODE] == "max_profit" and control.options().mode == "max_profit"
    assert gate.CONF_ALLOW_SELL not in site.data, "the legacy option is removed once migrated"
    await control.async_update_options({gate.CONF_MODE: "balanced"})
    again = BatteryControl(hass, controller, plan_source=_hold)
    await again.async_start()
    assert site.data[gate.CONF_MODE] == "balanced", "migrated once; the legacy option is never read again"
    assert again.options().mode == "balanced" and again.options().allow_sell, "Balanced sells through its gate"
    assert "battery_mode" in control.status()["options"]
    assert gate.CONF_ALLOW_SELL not in control.status()["options"]


async def test_a_stored_allow_sell_with_a_chosen_mode_is_removed_and_the_mode_kept(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    _options(hass, site, allow_sell=True)
    _mode(hass, site, "balanced")
    control = BatteryControl(hass, controller, plan_source=_hold)
    await control.async_start()
    assert site.data[gate.CONF_MODE] == "balanced" and gate.CONF_ALLOW_SELL not in site.data


async def test_balanced_and_max_profit_let_control_run_the_selling_action(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    for mode, sells in (("self_consumption", False), ("balanced", True), ("max_profit", True)):
        await control.async_update_options({gate.CONF_MODE: mode})
        assert ("export_discharge" in control.status()["allowed_actions"]) is sells


async def test_the_status_names_the_device_that_holds_a_disabled_control(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """The card opens the battery's device page from the checklist: the device of the first control to enable."""
    _site_entry, controller, _plant_calls = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller, plan_source=lambda _now: None)
    await control.async_start()
    assert control.status()["device_id"] is None
    registry = er.async_get(hass)
    registry.async_update_entity(SWITCH, disabled_by=er.RegistryEntryDisabler.USER)
    status = control.status()
    assert any(need.startswith("control_disabled:") for need in status["needs"])
    assert status["device_id"] == registry.async_get(SWITCH).device_id is not None


async def test_a_hardware_test_runs_under_shadow_only_in_minutes_and_leaves_the_routine_s_report_alone(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller, plan_source=_hold)
    await control.async_start()
    assert control.hardware_test_refusal() == "not_enabled"
    assert await control.async_hardware_test_start() == "not_enabled"
    _options(hass, site, enabled=True, shadow_only=True)
    control.facts = control._read_facts()
    assert control.hardware_test_refusal() is None
    assert await control.async_hardware_test_start() is None
    assert control.hardware_test_progress()["running"] and control.hardware_test_progress()["mode"] == "hold"
    assert control.state() == "shadow_only"
    started = dt_util.now()
    now = started
    while control.hardware_test_progress()["running"] and now < started + timedelta(minutes=15):
        now = await _looks(control, now, 1)
    progress = control.hardware_test_progress()
    assert not progress["running"] and now - started <= timedelta(minutes=10)
    assert {mode: row["outcome"] for mode, row in progress["report"]["modes"].items()} == {
        "hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored",
    }
    assert control.reports == {}, "the test never counts as the verification routine"
    assert control.state() == "shadow_only"
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"


async def test_a_hardware_test_lifts_a_block_an_earlier_run_left(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    # A write not taken a day earlier blocks the control until reset; the person's next test is that reset, or its
    # hold would wait for an executor that writes nothing and end in a command timeout.
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller, plan_source=_hold)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=True)
    control.facts = control._read_facts()
    # Looked at once with the control on, as on a site that opted in long before: the opt-in's own reset is spent.
    await _looks(control, dt_util.now(), 1)
    executor = control._executor()
    assert executor is not None
    executor.state = replace(executor.state, phase="blocked", blocked="write_not_taken:modbus_control:no_read_back")
    assert await control.async_hardware_test_start() is None
    started = dt_util.now()
    now = started
    while control.hardware_test_progress()["running"] and now < started + timedelta(minutes=15):
        now = await _looks(control, now, 1)
    outcomes = {mode: row["outcome"] for mode, row in control.hardware_test_progress()["report"]["modes"].items()}
    assert outcomes["hold"] == "obeyed"


async def test_a_hardware_test_goes_on_without_a_fixed_charge_that_does_not_fit_under_the_cap(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    # A plant that charges at its own power (Tesla's), here far more than the cap leaves: the charge step cannot run
    # at a safe size, so it is not applicable, nothing is charged, and the test still passes.
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    fixed = replace(commands_module.SIGENERGY_CONTROL, fixed_charge=True, fixed_charge_kw=50.0)
    battery_patch.patch(monkeypatch, "control_for", lambda brand, variant=None: fixed.with_hold(variant))
    control = BatteryControl(hass, controller, plan_source=_hold)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=True)
    control.facts = control._read_facts()
    assert await control.async_hardware_test_start() is None
    started = now = dt_util.now()
    while control.hardware_test_progress()["running"] and now < started + timedelta(minutes=15):
        now = await _looks(control, now, 1)
    report = control.hardware_test_progress()["report"]
    assert {mode: row["outcome"] for mode, row in report["modes"].items()} == {
        "hold": "obeyed", "charge": gate.NOT_APPLICABLE_FIXED_CHARGE, "discharge_house": "obeyed",
        "normal": "restored",
    }
    assert not any("Grid First" in str(call[2].get("option")) for call in plant.calls), "no charge was commanded"
    assert gate.hardware_test_passed(report, control._supported_modes())
    await control.async_stop()


async def test_a_hardware_test_charges_no_harder_than_the_batterys_own_charge_power_entity_takes(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    # A Venus A's Set Charge Power stops at 1500 W where the recipe allows 2500 W: the test's charge (2 kW) asks for
    # no more than the entity takes. Here the owner's plant's charge limit says 1.5 kW.
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    old = hass.states.get(CHARGE)
    hass.states.async_set(CHARGE, old.state, {**old.attributes, "max": 1.5})
    _bounded_sigenergy(monkeypatch)
    control = BatteryControl(hass, controller, plan_source=_hold)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=True)
    control.facts = control._read_facts()
    assert control._charge_entity_max_kw(control._executor().control) == 1.5
    assert await control.async_hardware_test_start() is None
    started = now = dt_util.now()
    while control.hardware_test_progress()["running"] and now < started + timedelta(minutes=15):
        now = await _looks(control, now, 1)
    # The charge step's limit is the last one written before Command Charging (Grid First); the others are a hold's 0
    # and the hand-backs to the limit as found.
    grid_first = next(index for index, call in enumerate(plant.calls) if "Grid First" in str(call[2].get("option")))
    charged = [call[2]["value"] for call in plant.calls[:grid_first] if call[2].get("entity_id") == CHARGE]
    assert charged[-1] == 1.5 < TEST_CHARGE_KW
    assert control.hardware_test_progress()["report"]["modes"]["charge"]["outcome"] == "obeyed"


async def test_a_hardware_test_stopped_hands_the_plant_back_at_once(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller, plan_source=_hold)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=True)
    control.facts = control._read_facts()
    assert await control.async_hardware_test_start() is None
    await _looks(control, dt_util.now() + timedelta(seconds=10), 3)
    assert hass.states.get(SWITCH).state == "on"
    await control.async_hardware_test_stop("hardware_test_deadline")
    assert not control.hardware_test_progress()["running"]
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"
    assert control.hardware_report is not None and control.hardware_report["completed"] is False


async def test_turning_control_off_under_a_hardware_test_hands_the_plant_back_before_the_answer(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    # A person's test runs under shadow only too, so the options did not allow writes before either: the opt-out
    # still ends the test and hands back all of it, not one role at the next looks.
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller, plan_source=_hold)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=True)
    control.facts = control._read_facts()
    assert await control.async_hardware_test_start() is None
    await _looks(control, dt_util.now() + timedelta(seconds=10), 3)
    assert hass.states.get(SWITCH).state == "on"
    status = await control.async_update_options({gate.CONF_ENABLED: False})
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"
    assert hass.states.get(CHARGE).state == "20.6" and not control.executor.state.holds_snapshot
    assert not control.hardware_test_progress()["running"] and status["state"] == "off"
    assert control.hardware_report is not None and control.hardware_report["completed"] is False


async def test_a_field_tested_recipe_or_a_beta_tester_leaves_shadow_only_off_by_default(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller)
    await control.async_start()
    control.facts = control._read_facts()
    # Sigenergy is field-tested (owner, 2026-12-02): shadow only is off by default, with nothing patched.
    assert control.options().shadow_only is False
    # A recipe that is not field-tested keeps it on by default.
    battery_patch.patch(monkeypatch, "recipe_field_tested", lambda _brand: False)
    assert control.options().shadow_only is True
    battery_patch.patch(monkeypatch, "recipe_field_tested", lambda brand: brand == "sigenergy")
    assert control.options().shadow_only is False
    _options(hass, site, shadow_only=True)
    assert control.options().shadow_only is True, "a stored value is kept"
    hass.config_entries.async_update_entry(
        site, data={key: value for key, value in site.data.items() if key != gate.CONF_SHADOW_ONLY}
    )
    battery_patch.patch(monkeypatch, "recipe_field_tested", lambda _brand: False)
    assert control.options().shadow_only is True
    battery_patch.patch(monkeypatch, "learning_gate_open", lambda _hass, _site: True)
    assert control.options().shadow_only is False, "a beta tester's site"


async def _tap_site(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], margin_a: float):
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    hass.config_entries.async_update_entry(site, data={**site.data, "safety_margin_a": margin_a})
    _field_tested(monkeypatch)
    _per_phase_plant(hass)
    battery_patch.patch(monkeypatch, "IMPORT_LIMIT_READ_BACK_S", 0.05)
    battery_patch.patch(monkeypatch, "IMPORT_LIMIT_READ_BACK_STEP_S", 0.01)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 15.0, None))
    await control._async_read_sources(dt_util.now())
    return site, control


def _number_service(hass: HomeAssistant, *, echo: bool = True) -> list[float]:
    """A `number.set_value` that records its values and, with `echo`, sets the entity's state as the plant reads it."""
    written: list[float] = []

    async def set_value(call) -> None:
        if call.data["entity_id"] != IMPORT_LIMIT:
            return  # the control's own writes once it runs (the charge power), not the import limit
        written.append(call.data["value"])
        if echo:
            state = hass.states.get(call.data["entity_id"])
            hass.states.async_set(call.data["entity_id"], str(call.data["value"]), state.attributes)

    hass.services.async_register("number", "set_value", set_value)
    return written


@pytest.mark.parametrize(("margin_a", "start", "target"), [(1.0, "13.8", 13.1), (0.0, "4294967.295", 13.8)])
async def test_the_tap_lowers_the_plant_s_import_limit_reads_it_back_and_then_says_it_acts(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any],
    margin_a: float, start: str, target: float,
) -> None:
    """The site's own margin sets the value (3 x (20 - margin) A x 231 V, rounded down); an unset limit is set too."""
    site, control = await _tap_site(hass, monkeypatch, hass_storage, margin_a)
    _import_limit(hass, start)
    written = _number_service(hass)
    assert control.import_limit_target_kw() == target
    assert await control.async_set_import_limit() is None
    assert written == [target]
    assert control.options().import_limit_acts is True
    assert control._import_limit_phase_refusal() is None
    cap = control.status()["grid_charge_cap"]
    assert cap["rule"] == "import_limit" and cap["import_limit"]["per_phase"]["holds"] is True


async def test_the_tap_never_raises_a_limit_already_low_enough(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, control = await _tap_site(hass, monkeypatch, hass_storage, 0.0)
    _import_limit(hass, "8.0")
    written = _number_service(hass)
    assert await control.async_set_import_limit() is None
    assert written == [], "a lower limit stays as it is"
    assert control.options().import_limit_acts is True


async def test_the_tap_says_it_acts_only_once_the_value_reads_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, control = await _tap_site(hass, monkeypatch, hass_storage, 1.0)
    _import_limit(hass, "13.8")
    written = _number_service(hass, echo=False)
    assert await control.async_set_import_limit() == "not_read_back"
    assert written == [13.1]
    assert control.options().import_limit_acts is False


async def test_the_tap_answers_when_the_integrations_call_never_does(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    # A call that hangs is given up on as every other battery write is: the card's request gets its answer.
    site, control = await _tap_site(hass, monkeypatch, hass_storage, 1.0)
    _import_limit(hass, "13.8")
    battery_patch.patch(monkeypatch, "CALL_TIMEOUT_S", 0.05)

    async def hang(_call: ServiceCall) -> None:
        await asyncio.Event().wait()

    hass.services.async_register("number", "set_value", hang)
    async with asyncio.timeout(5):
        assert await control.async_set_import_limit() == "write_failed"
    assert control.options().import_limit_acts is False
    assert [row["kind"] for row in control.log][-1] == "import_limit_write_failed"


async def test_the_tap_does_not_say_the_limit_acts_once_control_was_turned_off_while_it_waited(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, control = await _tap_site(hass, monkeypatch, hass_storage, 1.0)
    _import_limit(hass, "13.8")
    _options(hass, site, import_limit_acts=False)

    async def set_value(call: ServiceCall) -> None:
        if call.data["entity_id"] != IMPORT_LIMIT:
            return
        _options(hass, site, enabled=False)  # turned off while the tap's write is under way
        state = hass.states.get(IMPORT_LIMIT)
        hass.states.async_set(IMPORT_LIMIT, str(call.data["value"]), state.attributes)

    hass.services.async_register("number", "set_value", set_value)
    assert await control.async_set_import_limit() == "not_enabled"
    assert control.options().import_limit_acts is False
    # The lower limit stays, as any limit the tap wrote: it is never raised again.
    assert hass.states.get(IMPORT_LIMIT).state == "13.1"


async def test_the_tap_refuses_where_the_per_phase_hold_is_no_way(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, control = await _tap_site(hass, monkeypatch, hass_storage, 1.0)
    _per_phase_plant(hass, output_type="l1_l2_l3")
    _import_limit(hass, "13.8")
    written = _number_service(hass)
    assert await control.async_set_import_limit() == "output_type_not_supported"
    assert written == [] and control.options().import_limit_acts is False
    # A limit that is not in kW is not guessed at.
    _per_phase_plant(hass)
    hass.states.async_set(IMPORT_LIMIT, "13800", {"unit_of_measurement": "W"})
    assert await control.async_set_import_limit() == "unit_unknown"
    assert written == []


async def test_the_person_s_word_is_asked_last_so_a_closed_way_is_not_shown_as_one_tap(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """Not said to act and an Output Type the hold does not act with: the refusal names the Output Type, not the
    person's word, so the card offers no tap that cannot work (and the HA-down acceptance is offered instead)."""
    site, control = await _tap_site(hass, monkeypatch, hass_storage, 1.0)
    _per_phase_plant(hass, output_type="l1_l2_l3")
    _import_limit(hass, "13.8")
    _options(hass, site, import_limit_acts=False)
    assert control._import_limit_phase_refusal() == "output_type_not_supported"
    cap = control.status()["grid_charge_cap"]
    assert cap["import_limit"]["per_phase"]["why"] == "output_type_not_supported"
    assert cap["ha_down"]["offered"] is True
    _per_phase_plant(hass)
    assert control._import_limit_phase_refusal() == "not_said_to_act"
    assert control.status()["grid_charge_cap"]["import_limit"]["per_phase"]["set_kw"] == 13.1


@pytest.mark.parametrize(("start", "set_kw"), [("13.8", 13.1), ("13.15", None), ("4294967.295", 13.1)])
async def test_the_card_s_figure_is_what_the_tap_writes(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], start: str, set_kw: float | None
) -> None:
    """A limit that already guards (13.15 kW under 3 x 19 A x 231 V = 13.17) is left as it is, though above the
    rounded 13.1; "no limit" (the register's 4.3 GW) is lowered."""
    site, control = await _tap_site(hass, monkeypatch, hass_storage, 1.0)
    _import_limit(hass, start)
    written = _number_service(hass)
    assert control.status()["grid_charge_cap"]["import_limit"]["per_phase"]["set_kw"] == set_kw
    assert await control.async_set_import_limit() is None
    assert written == ([] if set_kw is None else [set_kw])


async def test_the_tap_writes_nothing_while_control_is_off_and_fails_closed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, control = await _tap_site(hass, monkeypatch, hass_storage, 1.0)
    _import_limit(hass, "13.8")
    written = _number_service(hass)
    _options(hass, site, enabled=False)
    assert await control.async_set_import_limit() == "not_enabled"
    _options(hass, site, enabled=True)
    hass.states.async_set(IMPORT_LIMIT, "13.8", {"unit_of_measurement": "kW", "max": 10})
    assert await control.async_set_import_limit() == "out_of_range"
    assert written == [] and control.options().import_limit_acts is False

    async def refuse(call) -> None:
        raise HomeAssistantError("refused")

    hass.services.async_register("number", "set_value", refuse)
    hass.states.async_set(IMPORT_LIMIT, "13.8", {"unit_of_measurement": "kW"})
    assert await control.async_set_import_limit() == "write_failed"
    assert control.options().import_limit_acts is False


async def test_the_tap_is_an_administrator_s_and_never_over_the_webhook(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    from custom_components.spotnav.api.battery_control import async_battery_control_answer

    site, control = await _tap_site(hass, monkeypatch, hass_storage, 1.0)
    _import_limit(hass, "13.8")
    written = _number_service(hass)
    answer = await async_battery_control_answer(hass, site, None, admin=False, set_import_limit=True)
    assert answer["error"] == "spotnav_not_admin"
    answer = await async_battery_control_answer(hass, site, None, admin=True, over_webhook=True, set_import_limit=True)
    assert answer["error"] == "spotnav_not_permitted_over_webhook"
    assert written == []
    answer = await async_battery_control_answer(hass, site, None, admin=True, set_import_limit=True)
    assert answer["ok"] is True and written == [13.1]
    assert answer["status"]["options"]["battery_control_import_limit_acts"] is True



async def test_the_tap_never_writes_over_a_limit_that_reads_nothing_nor_while_control_only_watches(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, control = await _tap_site(hass, monkeypatch, hass_storage, 1.0)
    written = _number_service(hass)
    # Not polled yet: it may hide a lower value set on purpose.
    _import_limit(hass, "unknown")
    assert control.status()["grid_charge_cap"]["import_limit"]["per_phase"]["set_kw"] is None
    assert await control.async_set_import_limit() == "not_read"
    # Shadow only: the plant is not written to ...
    _options(hass, site, shadow_only=True)
    _import_limit(hass, "13.8")
    assert await control.async_set_import_limit() == "shadow_only"
    assert written == [] and control.options().import_limit_acts is False
    # ... but a limit that already guards may be said to act (SpotNav's own option).
    _import_limit(hass, "12.0")
    assert await control.async_set_import_limit() is None
    assert written == [] and control.options().import_limit_acts is True


async def test_a_refused_change_writes_nothing_to_the_plant_first(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    from custom_components.spotnav.api.battery_control import async_battery_control_answer

    site, control = await _tap_site(hass, monkeypatch, hass_storage, 1.0)
    _import_limit(hass, "13.8")
    written = _number_service(hass)
    answer = await async_battery_control_answer(
        hass, site, {"battery_mode": "nonsense"}, admin=True, set_import_limit=True
    )
    assert answer["error"] == "spotnav_invalid_value" and written == []


class _Run:
    """A finished hardware test's verification with these outcomes."""

    done = True
    results: list[Any] = []

    def __init__(self, **outcomes: str) -> None:
        self.outcomes = outcomes

    def report(self) -> dict[str, Any]:
        return {"brand": "sigenergy", "started_at": dt_util.now().isoformat(), "modes": {
            mode: {"mode": mode, "outcome": outcome} for mode, outcome in self.outcomes.items()
        }}


def _hardware_test_ends(control: BatteryControl, **outcomes: str) -> None:
    control.verification, control._hw_run = _Run(**outcomes), True  # type: ignore[assignment]
    control._end_verification(dt_util.now())


_LIMITS_ONLY_PASS: Final = {"hold": "obeyed", "charge": "skipped", "discharge_house": "obeyed", "normal": "restored"}


_CODE: Final = {"kind": "control", "install": "ab" * 10, "firmware_digest": "00" * 6, "issued": "2026-11-25",
                 "brand": "sigenergy", "entered_at": "2026-11-25T12:00:00+01:00"}


async def _sign_up(hass: HomeAssistant, control: BatteryControl) -> None:
    """The person signed up as a tester (`battery/tester.py`): the sign-up stored and beta mode on."""
    from custom_components.spotnav.runtime import domain_data  # noqa: PLC0415

    control.tester = {"brand": "sigenergy", "asked_at": "2026-11-25T10:00:00+01:00", "ref": "SN-TEST"}
    await domain_data(hass).beta.async_set(on=True)


async def _approve(hass: HomeAssistant, control: BatteryControl) -> None:
    """The person signed up as a tester and entered the developer's control code (`battery/tester.py`)."""
    await _sign_up(hass, control)
    control.control_codes = {"sigenergy": dict(_CODE)}


async def _waiting_site(hass, monkeypatch, hass_storage, plan_source=_hold, *, approved: bool = True):
    """The owner's plant with a recipe that writes only after a hardware test and has no grid charge (FoxESS's limits
    only: its hardware test skips the charge step), opted in with shadow only stored off and the routine passed.
    `approved`: the person signed up as a tester and has the control code (the test still has to pass)."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    waiting = replace(commands_module.SIGENERGY_CONTROL, hardware_test_first=True, field_tested=False)
    waiting = replace(waiting, states={
        action: build for action, build in waiting.states.items() if action != commands_module.ACTION_GRID_CHARGE
    })
    recipe = {"control": waiting}
    battery_patch.patch(monkeypatch, "control_for", lambda brand, variant=None: recipe["control"].with_hold(variant))
    control = await _started(hass, site, controller, plan_source=plan_source)
    if approved:
        await _approve(hass, control)
    return site, controller, plant, control, recipe


async def test_a_recipe_that_writes_only_after_a_hardware_test_stays_shadow_only_until_the_plants_first_pass(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant, control, _recipe = await _waiting_site(hass, monkeypatch, hass_storage, approved=False)
    # Still shadow only, and the checklist says why: first the sign-up as a tester, which unlocks the test.
    assert control.options().shadow_only and control.state() == "shadow_only"
    assert control._needs()[-1] == control_module.NEED_TESTER_SIGNUP
    assert control.hardware_test_refusal() == control_module.NEED_TESTER_SIGNUP
    assert control.tester_view() == {"stage": "none", "brand": "sigenergy", "sent_at": None, "result_sent_at": None,
                                     "test_passed": False, "code_entered_at": None}
    await _sign_up(hass, control)
    assert control._needs()[-1] == control_module.NEED_HARDWARE_TEST_FIRST
    assert control.tester_view()["stage"] == "asked"
    # The hardware test itself is what it waits for: never refused for it.
    assert control.hardware_test_refusal() is None
    # A forced test action (the owner's service) is refused too: the gate is not shadow only's to override.
    for action in ("hold", "discharge_house"):
        with pytest.raises(TrialRefused) as refused:
            await control.async_trial(action, None, 5, force=True)
        assert refused.value.code == "hardware_test_first"
    now = dt_util.now()
    for index in range(3):
        await control.async_look(now + timedelta(seconds=10 * index))
    assert plant.calls == []
    assert any(row["kind"] == "would_do" for row in control.log)
    # A test that did not pass records nothing.
    _hardware_test_ends(control, hold="ignored", normal="restored")
    assert control.hardware_test_due() == control_module.NEED_HARDWARE_TEST_FIRST
    # One that passed is the plant's first pass and stands as the routine's check on this key, but control waits
    # for the developer's control code: the approval of that result. Still shadow only, nothing forced.
    control.reports.clear()
    _hardware_test_ends(control, **_LIMITS_ONLY_PASS)
    assert control.hardware_test_due() == control_module.NEED_CONTROL_CODE
    assert control.state() == "shadow_only" and control._needs()[-1] == control_module.NEED_CONTROL_CODE
    assert control.hardware_test_refusal() is None, "a later test is never refused for the code"
    with pytest.raises(TrialRefused) as refused:
        await control.async_trial("hold", None, 5, force=True)
    assert refused.value.code == "control_code"
    await control.async_look(now + timedelta(seconds=40))
    assert plant.calls == []
    # The code entered: both hold, control runs.
    control.control_codes = {"sigenergy": dict(_CODE)}
    assert control.tester_view()["stage"] == "control_code" and control.tester_view()["test_passed"]
    assert control.hardware_test_due() is None and control.state() == "on"
    assert control._data()["gate"]["hardware_brands"] == ["sigenergy"]
    assert control._data()["gate"]["control_codes"]["sigenergy"]["brand"] == "sigenergy"
    assert control_module.NEED_HARDWARE_TEST_FIRST not in control._needs()
    # Now a forced test action runs ...
    await control.async_trial("hold", None, 5, force=True)
    assert control.trial is not None and control._trial_allowed(control.trial, control.options())
    # ... until a later test on the same firmware fails: shadow only on that key, the test asked for again.
    _hardware_test_ends(control, **(_LIMITS_ONLY_PASS | {"discharge_house": "ignored"}))
    assert control.hardware_test_due() == control_module.NEED_HARDWARE_TEST_AGAIN
    assert control.state() == "shadow_only" and not control._trial_allowed(control.trial, control.options())
    await control.async_look(now + timedelta(seconds=60))
    assert control.trial is None
    with pytest.raises(TrialRefused) as refused:
        await control.async_trial("hold", None, 5, force=True)
    assert refused.value.code == "hardware_test_again"
    # A test that passes again lets control run again.
    _hardware_test_ends(control, **_LIMITS_ONLY_PASS)
    assert control.hardware_test_due() is None and control.state() == "on"
    await control.async_stop()


@pytest.mark.parametrize("change", ["firmware", "integration", "recipe"])
async def test_after_the_first_pass_a_change_is_checked_by_the_routine_and_only_its_failure_asks_for_the_test_again(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], change: str
) -> None:
    site, controller, plant, control, recipe = await _waiting_site(hass, monkeypatch, hass_storage)
    control.reports.clear()
    _hardware_test_ends(control, **_LIMITS_ONLY_PASS)
    first = control.firmware_key()
    assert control.state() == "on"
    if change == "firmware":
        hass.states.async_set(FIRMWARE, "V100R001C21SPC118")
    elif change == "integration":
        monkeypatch.setattr(BatteryControl, "_integration_version", lambda self, domain: "9.9.9")
    else:
        recipe["control"] = replace(recipe["control"], recipe_rev=2)
    control.facts = control._read_facts()
    assert control.firmware_key() != first
    # No person needed: control runs on with what passed here, and the routine checks the new key at the first
    # suitable moment of any hour, writing as it does.
    assert control.hardware_test_due() is None and not control.options().shadow_only
    assert control.state() == "on" and set(control.carried_from().values()) == {first}
    assert control.allowed() == control._supported(gate.allowed_actions(control.reports[first], control.options()))
    assert not any(need.startswith("hardware_test") for need in control._needs())
    evening = dt_util.as_local(dt_util.now()).replace(hour=11, minute=0)
    control._plan_source = lambda _now: None  # the plan leaves the battery to itself: the routine's moment
    await _looks(control, evening, 1)
    assert control.state() == "verifying" and control.status()["line"] == "checking_after_update"
    await control.async_stop()
    # Its pass: control goes on.
    control.verification = None
    _passed(control, charge="skipped")
    assert control.state() == "on" and control.hardware_test_due() is None
    # Its failure: shadow only and one line asking for the hardware test again, however many looks.
    _passed(control, hold="ignored", charge="skipped")
    assert control.state() == "shadow_only"
    for index in range(5):
        await control.async_look(evening + timedelta(hours=1, seconds=10 * index))
    needs = control.status()["needs"]
    assert needs.count(control_module.NEED_HARDWARE_TEST_AGAIN) == 1
    assert not any(need == control_module.NEED_HARDWARE_TEST_FIRST for need in needs)
    assert len(control.notes) == 0, "a checklist line that clears itself, never a note piling up"
    # The hardware test run again and passed on the new key: control goes on.
    _hardware_test_ends(control, **_LIMITS_ONLY_PASS)
    assert control.state() == "on" and control_module.NEED_HARDWARE_TEST_AGAIN not in control.status()["needs"]
    await control.async_stop()


async def test_a_recipe_on_the_releases_block_list_is_shadow_only_whatever_was_passed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant, control, recipe = await _waiting_site(hass, monkeypatch, hass_storage)
    control.reports.clear()
    _hardware_test_ends(control, **_LIMITS_ONLY_PASS)
    assert control.state() == "on"
    battery_patch.patch(monkeypatch, "blocked", lambda control, key: commands_module.blocked(
        control, key, (commands_module.Blocked("sigenergy", firmware="SPC117"),)
    ))
    assert control.recipe_blocked() and control.state() == "shadow_only"
    assert control_module.NEED_RECIPE_BLOCKED in control._needs()
    assert control.hardware_test_refusal() == "needs:recipe_blocked"
    with pytest.raises(TrialRefused) as refused:
        await control.async_trial("hold", None, 5, force=True)
    assert refused.value.code == "recipe_blocked"
    # Another firmware, or a revision the entry does not name, is not held back.
    entry = commands_module.Blocked("sigenergy", recipe_rev=2)
    assert not commands_module.blocked(recipe["control"], control.firmware_key(), (entry,))
    assert commands_module.blocked(replace(recipe["control"], recipe_rev=2), control.firmware_key(), (entry,))
    assert commands_module.BLOCKED == ()
    await control.async_stop()


async def test_a_hold_that_follows_the_sun_is_given_the_ha_down_cap_and_the_shipping_hold_none(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    now = dt_util.now()
    shipping = commands_module.SIGENERGY_CONTROL
    assert control.inputs(now, shipping, slot=("hold", 0.0, None)).hold_charge_cap_kw == 0.0
    variant = replace(commands_module.SIGENERGY_HOLDS[0], surplus=commands_module.SIGENERGY_HOLD_SURPLUS)
    following = replace(shipping, hold_variants=(variant,))
    # The balanced grid charge's HA-down cap, or no bound where the plant's import limit guards the fuse.
    monkeypatch.setattr(BatteryControl, "_charge_limits", lambda self, now, options, **_kw: (2.5, None))
    assert control.inputs(now, following, slot=("hold", 0.0, None)).hold_charge_cap_kw == 2.5
    monkeypatch.setattr(BatteryControl, "_charge_limits", lambda self, now, options, **_kw: (None, None))
    assert control.inputs(now, following, slot=("hold", 0.0, None)).hold_charge_cap_kw == math.inf
    assert control.inputs(now, following, slot=("grid_charge", 2.0, None)).hold_charge_cap_kw == 0.0


async def test_a_grid_charge_is_held_under_the_soft_level_and_stops_below_the_least_rate(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    now = dt_util.now()
    shipping = commands_module.SIGENERGY_CONTROL
    monkeypatch.setattr(BatteryControl, "_charge_limits", lambda self, now, options, **_kw: (10.0, None))
    # The site imports 4 kW of which the battery takes 3 kW: 1 kW without it.
    monkeypatch.setattr(BatteryControl, "_grid_import_kw", lambda self: 4.0)
    monkeypatch.setattr(BatteryControl, "_battery_power", lambda self: (3.0, 1.0))
    # No soft level: the plan's rate under the fuse's cap.
    monkeypatch.setattr(type(controller), "soft_level_rate_kw", lambda self, _now: None)
    assert control.inputs(now, shipping, slot=("grid_charge", 6.0, None)).rate_kw == 6.0
    # The period may average 5 kW: the charge takes the 4 kW the house leaves.
    monkeypatch.setattr(type(controller), "soft_level_rate_kw", lambda self, _now: 5.0)
    looked = control.inputs(now, shipping, slot=("grid_charge", 6.0, None))
    assert (looked.action, looked.rate_kw) == ("grid_charge", pytest.approx(4.0))
    # A rate below the plan's is left as it is.
    assert control.inputs(now, shipping, slot=("grid_charge", 2.0, None)).rate_kw == 2.0
    # The house alone takes the period's room: the charge stops (the plant's own way, as under the fuse's cap).
    monkeypatch.setattr(type(controller), "soft_level_rate_kw", lambda self, _now: 1.0)
    stopped = control.inputs(now, shipping, slot=("grid_charge", 6.0, None))
    assert (stopped.action, stopped.rate_kw) == ("self_consume", 0.0)
    await control.async_stop()


async def test_a_routine_step_that_could_not_be_judged_is_tried_again_at_a_later_suitable_moment_without_a_prompt(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    _passed(control, charge="not_judgeable:grid_charge_cap")
    report = control.report()
    # Control runs on what passed; the charge is tried again by the routine by itself, and nothing is asked.
    assert control.state() == "on" and "charge" in gate.modes_to_run(report)
    assert gate.report_status(report) == "passed" and gate.needs_run(report)
    assert control.status()["needs"] == []
    assert control.notes == []
    await control.async_stop()


async def test_a_bumped_recipe_revision_keys_every_report_read_with_it(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    bumped = replace(commands_module.SIGENERGY_CONTROL, recipe_rev=2)
    battery_patch.patch(monkeypatch, "control_for", lambda brand, variant=None: bumped.with_hold(variant))
    control = await _started(hass, site, controller, plan_source=_hold)
    key = control.firmware_key()
    assert key.endswith(" r2") and gate.firmware_known(key)
    # The per-phase mapping is read from the report under that key, as the report itself is.
    _passed(control, per_phase="obeyed")
    assert control.state() == "on" and control._phases_mapped()
    await control.async_stop()


async def test_roles_a_hand_back_could_not_write_are_named_with_what_to_set_by_hand_until_they_read_so(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    executor = control._executor()
    assert executor is not None
    executor.state = replace(
        executor.state, phase="blocked", blocked="restore_failed:control_mode,charge_limit", action="hold",
        unrestored=("charge_limit", "control_mode"), entities={"control_mode": MODE, "charge_limit": CHARGE},
        restore_values={"charge_limit": 20.6}, snapshot={"charge_limit": "20.6"},
    )
    needs = control.status()["needs"]
    # In the hand-back's order: the mode (the brand's normal) before the limit (as found).
    assert f"restore_by_hand:{MODE}=Maximum Self Consumption|{CHARGE}=20.6" in needs
    # Gone once the executor no longer holds them (written again, or set by hand and read so).
    executor.state = replace(executor.state, phase="idle", blocked=None, unrestored=())
    assert not any(need.startswith("restore_by_hand") for need in control.status()["needs"])
    await control.async_stop()


async def test_an_export_limit_a_hand_back_could_not_write_is_named_with_what_to_set_by_hand_until_handed_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    _export_limit(hass)
    sell = {"now": -12.0}
    control = await _started(hass, site, controller, plan_source=lambda _now: None, sell_source=lambda _now: sell["now"])
    now = await _looks(control, dt_util.now(), 4)
    assert hass.states.get(EXPORT).state == "0" and control.export_executor.state.phase == "active"
    plant.read_only = True  # the integration takes the write and changes nothing
    sell["now"] = 3.0
    now += timedelta(minutes=5)
    for _ in range(200):
        if control.export_executor.state.phase == "blocked":
            break
        now = await _looks(control, now, 1, step_s=60.0)
    export = control.export_executor.state
    assert export.phase == "blocked" and (export.blocked or "").startswith("restore_failed")
    # Every sale waits under it; the person is told what to set, as for the battery's own roles.
    assert f"restore_by_hand:{EXPORT}=11.5" in control.status()["needs"]
    plant.read_only = False
    await _looks(control, now + timedelta(hours=2), 6)
    assert hass.states.get(EXPORT).state == "11.5" and control.export_executor.state.phase == "idle"
    assert not any(need.startswith("restore_by_hand") for need in control.status()["needs"])
    await control.async_stop()


async def test_a_restore_that_follows_the_maximum_is_named_by_hand_as_the_entitys_maximum(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    executor = control._executor()
    assert executor is not None
    hass.states.async_set(CHARGE, "3000", {"max": 5200.0, "follows_max": False})
    executor.state = replace(
        executor.state, phase="blocked", blocked="restore_failed:charge_limit", action="hold",
        unrestored=("charge_limit",), entities={"charge_limit": CHARGE},
        restore_values={"charge_limit": commands_module.FOLLOWS_MAX}, snapshot={"charge_limit": "follows_max"},
    )
    # The number to set, never the recipe's own word for "follows its maximum".
    assert f"restore_by_hand:{CHARGE}=5200" in control.status()["needs"]
    await control.async_stop()


async def test_a_mirrored_battery_has_no_dead_man_time_for_a_hardware_test(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    control.facts = replace(control.facts, brand="solis")
    assert control.hardware_test_deadman() and control.hardware_test_deadman_s() is not None
    # Read only (mirrored from another Home Assistant): no recipe, so no dead-man step and no time for one.
    control.facts = replace(control.facts, read_only="remote_homeassistant")
    assert not control.hardware_test_deadman()
    assert control.hardware_test_deadman_s() is None
    await control.async_stop()


async def _stored_hold(hass, monkeypatch, hass_storage):
    """A site whose hold was cut short at a stop: its snapshot is in the store, the plant still holds."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    await _looks(control, dt_util.now(), 6)
    assert hass.states.get(CHARGE).state == "0"
    plant.raises = True
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 0.05)
    await control.async_shutdown()
    plant.raises = False
    assert hass_storage[store_key(site.entry_id)]["data"]["state"]["snapshot"]
    return site, controller, plant


async def test_a_stored_snapshot_whose_recipe_is_gone_is_kept_and_handed_back_once_the_recipe_is_there_again(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    site, controller, plant = await _stored_hold(hass, monkeypatch, hass_storage)
    key = store_key(site.entry_id)
    snapshot = dict(hass_storage[key]["data"]["state"]["snapshot"])
    # A release without the brand's recipe: nothing can be written back, and nothing is thrown away.
    with monkeypatch.context() as patch:
        battery_patch.patch(patch, "control_for", lambda brand, variant=None: None)
        control = BatteryControl(hass, controller, plan_source=_hold)
        await control.async_start()
        assert control.executor is None and hass.states.get(SWITCH).state == "on"
        await control.async_tick()
        await control.async_save()
        kept = hass_storage[key]["data"]["orphaned"]
        assert [row["key"] for row in kept] == ["battery"] and kept[0]["state"]["snapshot"] == snapshot
        assert "state" not in hass_storage[key]["data"]
        assert "no recipe" in caplog.text and CHARGE in caplog.text
        assert control.snapshot()["orphaned"] == [{
            "key": "battery", "brand": "sigenergy", "entities": kept[0]["state"]["entities"],
            "restore_values": kept[0]["state"]["restore_values"],
        }]
        await control.async_shutdown()
        assert hass_storage[key]["data"]["orphaned"] == kept, "still kept after the unload"
        # Removing the site keeps the store too: its restore values are the only record.
        await BatteryControl.async_remove_stored(hass, site.entry_id, dict(site.data))
        assert hass_storage[key]["data"]["orphaned"] == kept
    assert hass.states.get(CHARGE).state == "0", "the plant still holds"
    # The recipe is there again: handed back at the start, before anything else.
    control = BatteryControl(hass, controller, plan_source=None)
    await control.async_start()
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(DISCHARGE).state == "23.04"
    await control.async_save()
    assert "orphaned" not in hass_storage[key]["data"]
    assert not hass_storage[key]["data"]["state"]["snapshot"]
    await control.async_shutdown()


async def test_removing_the_site_keeps_a_stored_snapshot_whose_recipe_is_gone(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _stored_hold(hass, monkeypatch, hass_storage)
    key = store_key(site.entry_id)
    battery_patch.patch(monkeypatch, "control_for", lambda brand, variant=None: None)
    await BatteryControl.async_remove_stored(hass, site.entry_id, dict(site.data))
    assert key in hass_storage and hass_storage[key]["data"]["state"]["snapshot"]


async def test_a_stored_export_limit_whose_recipe_is_gone_is_kept_and_handed_back_once_it_is_there_again(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    _export_limit(hass)
    control = await _started(hass, site, controller, plan_source=None, sell_source=lambda _now: -12.0)
    await _looks(control, dt_util.now(), 6)
    assert hass.states.get(EXPORT).state == "0"
    plant.raises = True
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 0.05)
    await control.async_shutdown()
    plant.raises = False
    key = store_key(site.entry_id)
    assert hass_storage[key]["data"]["export"]["state"]["snapshot"]
    with monkeypatch.context() as patch:
        battery_patch.patch(patch, "export_control_for", lambda brand: None)
        battery_patch.patch(patch, "read_export_facts", lambda hass, config: (None, {}, None))
        control = BatteryControl(hass, controller, plan_source=None)
        await control.async_start()
        await control.async_save()
        assert [row["key"] for row in hass_storage[key]["data"]["orphaned"]] == ["export"]
        assert hass.states.get(EXPORT).state == "0"
        await control.async_shutdown()
    control = BatteryControl(hass, controller, plan_source=None)
    await control.async_start()
    assert hass.states.get(EXPORT).state == "11.5"
    await control.async_save()
    assert "orphaned" not in hass_storage[key]["data"]
    await control.async_shutdown()


@pytest.mark.parametrize("first", ["trial", "hardware_test"])
async def test_a_test_action_and_a_hardware_test_asked_for_during_a_look_never_both_start(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], first: str
) -> None:
    """Both are asked for while a look runs (it holds the lock): each passed its checks before the other started.
    The one that gets the lock first starts; the other is refused as if asked a moment later."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=None)
    assert control.hardware_test_refusal() is None

    async def trial() -> str:
        try:
            await control.async_trial("hold", None, 5, force=True)
        except TrialRefused as refused:
            return f"refused:{refused}"
        return "started"

    async def hardware_test() -> str:
        return str(await control.async_hardware_test_start())

    asks = {"trial": trial, "hardware_test": hardware_test}
    order = [first, *(name for name in asks if name != first)]
    await control._lock.acquire()
    tasks = {}
    for name in order:
        tasks[name] = hass.async_create_task(asks[name]())
        await asyncio.sleep(0)  # up to the lock, its checks passed
    control._lock.release()
    answers = {name: await task for name, task in tasks.items()}
    if first == "trial":
        assert answers == {"trial": "started", "hardware_test": "trial"}
        assert control.trial is not None and control.verification is None
    else:
        assert answers == {"hardware_test": "None", "trial": "refused:verifying"}
        assert control.trial is None and control.verification is not None
    await control.async_stop()


async def test_a_start_cut_short_before_the_orphans_were_read_never_stores_them_away(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """Home Assistant stops while the start still checks the control codes: the unload stores the state, and a
    snapshot kept for a brand without a recipe must still be in it."""
    site, controller, plant = await _stored_hold(hass, monkeypatch, hass_storage)
    key = store_key(site.entry_id)
    data = hass_storage[key]["data"]
    orphan = {"key": "battery", **{name: data.pop(name) for name in ("state", "ledger", "monitor")}}
    orphan["state"] = {**orphan["state"], "brand": "gone_since"}
    data["orphaned"] = [orphan]
    reached = asyncio.Event()

    async def waits(self) -> None:
        reached.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(BatteryControl, "_async_check_codes", waits)
    control = BatteryControl(hass, controller, plan_source=None)
    control._start_task = hass.async_create_task(control.async_start())
    await reached.wait()
    await control.async_shutdown()
    assert hass_storage[key]["data"]["orphaned"] == [orphan]


async def test_malformed_stored_orphans_never_fail_a_start_the_diagnostics_or_a_removal(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _stored_hold(hass, monkeypatch, hass_storage)
    key = store_key(site.entry_id)
    junk = [
        1, "text", None, ["battery"], {"key": "other", "state": {}}, {"key": "battery"},
        {"key": "battery", "state": "text"}, {"key": "export", "state": [1, 2]},
        {"key": "battery", "state": {"brand": 5, "snapshot": "text", "entities": 7, "restore_values": [1]}},
        {"key": "export", "state": {"brand": "sigenergy", "phase": "restoring", "target": 3}, "ledger": 4, "monitor": "x"},
    ]
    for stored in (junk, "text", {"key": "battery"}, 7):
        hass_storage[key]["data"]["orphaned"] = stored
        control = BatteryControl(hass, controller, plan_source=None)
        await control.async_start()
        assert isinstance(control.snapshot()["orphaned"], list)
        for row in control.snapshot()["orphaned"]:
            assert row["key"] in ("battery", "export")
        await control.async_save()
        await control.async_shutdown()
    # The real snapshot was handed back at the first start; the removal reads the same rows without failing.
    hass_storage[key]["data"]["orphaned"] = junk
    await BatteryControl.async_remove_stored(hass, site.entry_id, dict(site.data))


# --- a sale and SpotNav's own export limit --------------------------------------------------------------------------


async def _selling_site(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]):
    """A site that may sell, with the export limit, a plan and a sell price a test moves, and a plant that under an
    export limit of 0 only covers the house. `refuse`: the export limit's writes are refused while set."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    _export_limit(hass)
    _mode(hass, site, "balanced")
    world: dict[str, Any] = {"sell": -12.0, "slot": None, "refuse": False}
    control = await _started(
        hass, site, controller, plan_source=lambda _now: world["slot"], sell_source=lambda _now: world["sell"]
    )
    original = plant._handler("number", "set_value")

    async def set_value(call: ServiceCall) -> None:
        if world["refuse"] and call.data["entity_id"] == EXPORT:
            plant.calls.append(("number", "set_value", dict(call.data)))
            raise HomeAssistantError("Modbus write failed")
        await original(call)

    hass.services.async_register("number", "set_value", set_value)

    def power_kw() -> float:
        selling = hass.states.get(SWITCH).state == "on" and "Discharging" in hass.states.get(MODE).state
        if not selling or hass.states.get(EXPORT).state == "0":
            return -HOUSE_KW
        return -float(hass.states.get(DISCHARGE).state)

    plant.power_kw = power_kw  # type: ignore[method-assign]
    return site, control, plant, world


async def test_a_sale_starts_only_once_spotnavs_own_export_limit_is_handed_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, control, plant, world = await _selling_site(hass, monkeypatch, hass_storage)
    now = await _looks(control, dt_util.now(), 4)
    assert hass.states.get(EXPORT).state == "0" and control.export_executor.state.phase == "active"
    plant.calls.clear()
    world["sell"], world["slot"] = 3.0, ("export_discharge", 4.0, None)
    now = await _looks(control, now + timedelta(minutes=5), 1)
    # The look in which the price turned: the limit goes back, and nothing of the sale is written yet.
    assert plant.calls == [("number", "set_value", {"entity_id": EXPORT, "value": 11.5})]
    assert [row["reason"] for row in control.log if row["kind"] == "restricted"] == ["export_limit_held"]
    now = await _looks(control, now, 8)
    assert control.export_executor.state.phase == "idle" and hass.states.get(EXPORT).state == "11.5"
    assert control.executor.state.phase == "active" and control.executor.state.action == "export_discharge"
    assert hass.states.get(MODE).state == "Command Discharging (PV First)" and hass.states.get(DISCHARGE).state == "4"
    assert control.executor.state.blocked is None


async def test_a_sale_does_not_start_while_the_export_limits_hand_back_fails_and_battery_control_runs_on(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, control, plant, world = await _selling_site(hass, monkeypatch, hass_storage)
    now = await _looks(control, dt_util.now(), 4)
    world["refuse"] = True
    world["sell"], world["slot"] = 3.0, ("export_discharge", 4.0, None)
    now = await _looks(control, now + timedelta(minutes=5), 90)
    battery = control.executor
    assert hass.states.get(EXPORT).state == "0" and control.export_executor.state.holds_snapshot
    assert (battery is None or battery.state.phase == "idle") and hass.states.get(SWITCH).state == "off"
    assert not any(row["kind"] == "enter" and row["reason"] == "export_discharge" for row in control.log)
    assert control.status()["line"] == "on", "nothing of battery control is blocked"
    # A hold the plan asks for meanwhile runs as ever.
    world["slot"] = ("hold", 0.0, None)
    now = await _looks(control, now, 6)
    assert control.executor.state.phase == "active" and control.executor.state.action == "hold"
    # The limit can be written again: it goes back, and the sale the plan then asks for starts.
    world["refuse"], world["slot"] = False, ("export_discharge", 4.0, None)
    now = await _looks(control, now + timedelta(minutes=20), 30)
    assert hass.states.get(EXPORT).state == "11.5" and control.export_executor.state.phase == "idle"
    assert control.executor.state.action == "export_discharge" and control.executor.state.phase == "active"


async def test_an_export_limit_someone_else_holds_at_0_does_not_hold_a_sale_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    # Not SpotNav's own: its instance holds nothing, so the sale is commanded as planned (what the plant then does
    # under the person's limit is judged as any command).
    site, control, plant, world = await _selling_site(hass, monkeypatch, hass_storage)
    world["sell"] = 3.0
    hass.states.async_set(EXPORT, "0", dict(hass.states.get(EXPORT).attributes))
    world["slot"] = ("export_discharge", 4.0, None)
    await _looks(control, dt_util.now(), 6)
    assert control.export_executor is None or not control._holding(control.export_executor)
    assert hass.states.get(MODE).state == "Command Discharging (PV First)" and hass.states.get(EXPORT).state == "0"
    assert not any(row["kind"] == "restricted" for row in control.log)


# --- a site turned off while its plant is still held: the lasting message -----------------------------------------


def _by_hand_issue(hass: HomeAssistant, site: MockConfigEntry):
    from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415

    return ir.async_get(hass).async_get_issue("spotnav", f"battery_set_back_by_hand_{site.entry_id}")


async def _held_own(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]):
    """A site whose own battery control (the entry's) holds the plant under a hold, with short stop times."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, own=True)
    control = controller.battery_control
    for _ in range(200):
        if control._started:
            break
        await asyncio.sleep(0.01)
    control._plan_source = _hold
    _on(hass, site, control)
    await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active" and hass.states.get(CHARGE).state == "0"
    battery_patch.patch(monkeypatch, "CALL_TIMEOUT_S", 0.05)
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 0.2)
    battery_patch.patch(monkeypatch, "HAND_BACK_LOOK_S", 0.02)
    return site, plant


async def test_a_site_turned_off_while_the_plant_cannot_be_handed_back_says_lastingly_what_to_set_by_hand(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    from homeassistant.config_entries import ConfigEntryDisabler  # noqa: PLC0415

    site, plant = await _held_own(hass, monkeypatch, hass_storage)
    plant.hangs = True
    await hass.config_entries.async_set_disabled_by(site.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    issue = _by_hand_issue(hass, site)
    assert issue is not None and issue.is_persistent and not issue.is_fixable, "kept by Home Assistant over a restart"
    assert issue.translation_key == "battery_set_back_by_hand"
    values = issue.translation_placeholders["values"]
    # Each entity with the value to set, in the hand-back's order; the charge limit never set is the rating.
    assert values == f"{MODE}=Maximum Self Consumption, {SWITCH}=off, {CHARGE}=20.6, {DISCHARGE}=23.04"
    # Another entry's change (the Repairs sync) leaves it.
    from custom_components.spotnav.repairs import async_sync_resolution_repairs  # noqa: PLC0415

    await async_sync_resolution_repairs(hass)
    assert _by_hand_issue(hass, site) is not None
    assert issue.translation_placeholders["site"] == site.title
    # Enabled again with the plant answering: the start hands back, and the message goes.
    plant.hangs = False
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 30.0)
    await hass.config_entries.async_set_disabled_by(site.entry_id, None)
    await hass.async_block_till_done()
    control = site_controller_for(hass, site.entry_id).battery_control
    for _ in range(300):
        if control._started:
            break
        await asyncio.sleep(0.01)
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(CHARGE).state == "20.6"
    assert _by_hand_issue(hass, site) is None
    await control.async_shutdown()


async def test_a_disabled_site_removed_while_the_plant_cannot_be_handed_back_takes_its_message_with_it(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    from homeassistant.config_entries import ConfigEntryDisabler  # noqa: PLC0415

    site, plant = await _held_own(hass, monkeypatch, hass_storage)
    plant.hangs = True
    await hass.config_entries.async_set_disabled_by(site.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert _by_hand_issue(hass, site) is not None
    await hass.config_entries.async_remove(site.entry_id)
    await hass.async_block_till_done()
    # The stored hand-back failed again: the store is kept (its restore values are the only record), but the
    # message names a site that is gone and would never clear.
    assert hass_storage[store_key(site.entry_id)]["data"]["state"]["snapshot"]
    assert hass.states.get(CHARGE).state == "0"
    assert _by_hand_issue(hass, site) is None


async def test_a_site_enabled_again_with_the_plant_still_away_keeps_the_message_until_it_is_handed_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    from homeassistant.config_entries import ConfigEntryDisabler  # noqa: PLC0415

    site, plant = await _held_own(hass, monkeypatch, hass_storage)
    plant.hangs = True
    await hass.config_entries.async_set_disabled_by(site.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert _by_hand_issue(hass, site) is not None
    await hass.config_entries.async_set_disabled_by(site.entry_id, None)
    await hass.async_block_till_done()
    control = site_controller_for(hass, site.entry_id).battery_control
    for _ in range(300):
        if control._started:
            break
        await asyncio.sleep(0.01)
    assert control._started and control.executor.state.holds_snapshot and _by_hand_issue(hass, site) is not None
    plant.hangs = False
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 30.0)
    await _looks(control, dt_util.now() + timedelta(minutes=20), 8)
    assert not control.executor.state.holds_snapshot and hass.states.get(SWITCH).state == "off"
    assert _by_hand_issue(hass, site) is None
    await control.async_shutdown()


@pytest.mark.parametrize("how", ["disabled_and_handed_back", "reloaded_plant_away", "home_assistant_stops_plant_away"])
async def test_no_lasting_message_where_the_hand_back_is_done_or_a_start_follows(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], how: str
) -> None:
    from homeassistant.config_entries import ConfigEntryDisabler  # noqa: PLC0415

    site, plant = await _held_own(hass, monkeypatch, hass_storage)
    control = site_controller_for(hass, site.entry_id).battery_control
    if how == "disabled_and_handed_back":
        battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 30.0)
        await hass.config_entries.async_set_disabled_by(site.entry_id, ConfigEntryDisabler.USER)
        assert hass.states.get(SWITCH).state == "off" and hass.states.get(CHARGE).state == "20.6"
    elif how == "reloaded_plant_away":
        plant.hangs = True
        await hass.config_entries.async_unload(site.entry_id)
        assert control.executor.state.holds_snapshot
    else:
        plant.hangs = True
        await control.async_shutdown()
        assert control.executor.state.holds_snapshot
    await hass.async_block_till_done()
    assert _by_hand_issue(hass, site) is None
    plant.hangs = False


# --- a recipe revision that adds a kind of command waits for a person's test of it ------------------------------------


async def test_a_revision_that_adds_a_sale_keeps_control_running_and_the_sale_closed_until_a_persons_test(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """A 3.0 Fronius-like plant: a person's test passed hold, the grid charge and the house, and control runs. A new
    revision adds its own sale. Control never stops: hold, charge and house run on; the sale stays closed for the plan
    and the routine never runs it, and the checklist asks for the hardware test; a person's test with the sale opens
    it."""
    site, controller, plant, control, recipe = await _waiting_site(hass, monkeypatch, hass_storage)
    recipe["control"] = replace(recipe["control"], states=dict(commands_module.SIGENERGY_CONTROL.states))
    control.reports.clear()
    _hardware_test_ends(control, hold="obeyed", charge="obeyed", discharge_house="obeyed", normal="restored")
    assert control.state() == "on"
    assert control._data()["gate"]["hardware_modes"] == {"sigenergy": ["charge", "discharge_house", "hold"]}
    before = control.allowed()
    assert {"hold", "grid_charge", "discharge_house"} <= before
    recipe["control"] = replace(recipe["control"], sale_step=True, recipe_rev=recipe["control"].recipe_rev + 1)
    # Control runs on, the sale closed.
    assert control.hardware_test_due() is None and control.state() == "on" and control.options().writes
    allowed = control.allowed()
    assert {"hold", "grid_charge", "discharge_house"} <= allowed and "export_discharge" not in allowed
    assert control.unshown_modes() == {"sale"} and control.closed_actions() == {"export_discharge"}
    # The routine never runs the sale, from a fresh key or a pending report.
    assert "sale" not in (control._routine_modes() or ())
    key = control.firmware_key()
    control.reports[key] = {"brand": "sigenergy", "attempts": 1, "modes": {
        "hold": {"outcome": "obeyed"}, "charge": {"outcome": "obeyed"}, "discharge_house": {"outcome": "obeyed"},
        "normal": {"outcome": "restored"},
    }}
    assert not control._check_due(control.reports[key])
    # The checklist says a hardware test opens the new kind.
    assert f"{control_module.NEED_HARDWARE_TEST_AGAIN}:sale" in control._needs()
    # A person's test with the sale passed opens it.
    _hardware_test_ends(
        control, hold="obeyed", charge="obeyed", discharge_house="obeyed", sale="obeyed", normal="restored",
    )
    assert control.unshown_modes() == frozenset() and control.closed_actions() == frozenset()
    assert "export_discharge" in control.allowed()
    assert not any(need.startswith(control_module.NEED_HARDWARE_TEST_AGAIN) for need in control._needs())
    await control.async_stop()


async def test_a_plant_passed_before_the_modes_were_recorded_reads_them_from_its_reports(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant, control, recipe = await _waiting_site(hass, monkeypatch, hass_storage)
    control.reports.clear()
    _hardware_test_ends(control, **_LIMITS_ONLY_PASS)
    control.hardware_modes = {}  # a store from before the record
    assert control.unshown_modes() == frozenset()
    # A grid charge added (its step was skipped before: the recipe had none): closed, the rest runs on.
    recipe["control"] = replace(recipe["control"], states=dict(commands_module.SIGENERGY_CONTROL.states))
    assert control.unshown_modes() == {"charge"} and control.state() == "on"
    assert "grid_charge" not in control.allowed() and "hold" in control.allowed()
    assert control.plan_grid_charge_cap(dt_util.now()) == (0.0, control_module.RULE_NO_GRID_CHARGE)
    await control.async_stop()


def test_field_tested_and_ungated_recipes_never_wait_for_a_new_mode() -> None:
    for brand in ("sigenergy", "solis"):
        control = commands_module.control_for(brand)
        assert control is not None and (not control.hardware_test_first or control.field_tested), brand


@pytest.mark.parametrize("brand", ["fronius", "sungrow"])
def test_a_fronius_or_sungrow_plant_passed_without_the_sale_waits_for_a_persons_sale_step(brand: str) -> None:
    """A plant of a brand whose recipe now sells by a command of its own (Fronius's charge limit below 0, Sungrow's
    Forced discharge) whose person's test passed before the sale existed: the sale is unshown, so the person's test
    is asked for again before the routine may run it."""
    from custom_components.spotnav.battery.control.gate_record import GateRecord  # noqa: PLC0415
    from custom_components.spotnav.battery.verify import supported_modes  # noqa: PLC0415

    recipe = commands_module.control_for(brand)
    assert recipe is not None and recipe.sale_step

    class Plant(GateRecord):
        def __init__(self) -> None:
            self.hardware_modes: dict[str, list[str]] = {}
            self.reports = {"A | x 1": {"brand": brand, "modes": {
                "hold": {"outcome": "obeyed"}, "charge": {"outcome": "obeyed"},
                "discharge_house": {"outcome": "obeyed"}, "normal": {"outcome": "restored"},
            }}}

        def _supported_modes(self) -> frozenset[str]:
            return supported_modes(recipe)

    plant = Plant()
    assert plant._modes_unshown(recipe) == {"sale"}
    plant.hardware_modes = {brand: sorted(plant._test_modes())}
    assert plant._modes_unshown(recipe) == frozenset()


async def test_the_routine_runs_the_sale_step_only_in_a_mode_that_sells(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """The unattended routine never sells for a site whose mode does not sell (Self-consumption); the person's hardware
    test still runs its sale step."""
    site, controller, plant, control, recipe = await _waiting_site(hass, monkeypatch, hass_storage)
    recipe["control"] = replace(recipe["control"], sale_step=True)
    hass.config_entries.async_update_entry(site, data={**site.data, gate.CONF_MODE: "self_consumption"})
    assert not control.options().allow_sell
    key = control.firmware_key()
    control.reports[key] = {"brand": "sigenergy", "attempts": 1, "modes": {
        "hold": {"outcome": "obeyed"}, "discharge_house": {"outcome": "not_judgeable:house_deficit_unknown"},
        "normal": {"outcome": "restored"},
    }}
    assert control._begin_verification(dt_util.now()) is not None
    assert [result.mode for result in control.verification.results if result.mode != "normal"] == ["discharge_house"]
    control.verification = None
    # A pending sale alone is nothing for the routine to do here.
    control.reports[key]["modes"]["discharge_house"] = {"outcome": "obeyed"}
    assert not control._check_due(control.reports[key])
    hass.config_entries.async_update_entry(site, data={**site.data, gate.CONF_MODE: "max_profit"})
    assert control._check_due(control.reports[key])
    control.verification = None
    await control.async_stop()


async def test_spotnavs_own_command_left_after_a_failed_hand_back_is_its_own_acting(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """A hand-back that could not write the plant back keeps the snapshot: what the plant shows meanwhile is SpotNav's
    own leftover command, never another system's."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    battery_patch.patch(monkeypatch, "CALL_TIMEOUT_S", 0.05)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active"
    plant.hangs = True
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 0.1)
    async with asyncio.timeout(5):
        await control.async_update_options({gate.CONF_ENABLED: False})
    assert control.executor.state.holds_snapshot
    # The hand-back given up on (the plant never answered), long after any hand-back's grace.
    control.executor.state = replace(control.executor.state, phase="blocked", released_at=None)
    assert control.acting()
    plant.hangs = False


async def test_releasing_control_ends_a_told_wait_for_the_phase_readings(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """Control leaving "on" hands back through `_async_release`; the Repairs notice of a wait for the phase readings
    (only ever looked at in a step) goes with it."""
    from custom_components.spotnav.battery.control.readings_wait import issue_id  # noqa: PLC0415
    from custom_components.spotnav.const import DOMAIN as SPOTNAV  # noqa: PLC0415
    from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415

    site, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    now = dt_util.now()
    control.phase_wait.look(hass, site.entry_id, "Home", now - timedelta(hours=1), True, [])
    control.phase_wait.look(hass, site.entry_id, "Home", now, True, [])
    assert ir.async_get(hass).async_get_issue(SPOTNAV, issue_id(site.entry_id)) is not None
    await control._async_release(now, "disabled")
    assert ir.async_get(hass).async_get_issue(SPOTNAV, issue_id(site.entry_id)) is None
    assert not control.phase_wait.told


async def test_a_write_to_an_unavailable_entity_is_said_and_not_taken(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """Home Assistant skips an entity service's call to an unavailable entity without an error (an EcoFlow's Modbus
    control switch, 19 Dec): the write would read as taken and fail only on its read-back."""
    from custom_components.spotnav.battery.executor import Op  # noqa: PLC0415

    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)
    await _looks(control, dt_util.now(), 2)
    calls = len(plant.calls)
    hass.states.async_set(DISCHARGE, "unavailable", hass.states.get(DISCHARGE).attributes)
    op = Op(role="discharge_limit", method="number", entity_id=DISCHARGE, value=0.0)
    assert await control._async_write(op, control.executor, allowed=True) == "service_failed"
    said = [row for row in control.log if row["kind"] == "entity_unavailable"]
    assert said and said[-1]["entity_id"] == DISCHARGE and said[-1]["reason"] == "discharge_limit"
    assert len(plant.calls) == calls, "no call made"
    # Still unavailable at the next look: not taken, and not said again.
    assert await control._async_write(op, control.executor, allowed=True) == "service_failed"
    assert len([row for row in control.log if row["kind"] == "entity_unavailable"]) == len(said)
    # Readable again: written as ever, and a later outage is said again.
    hass.states.async_set(DISCHARGE, "10", hass.states.get(DISCHARGE).attributes)
    assert await control._async_write(op, control.executor, allowed=True) is None
    assert len(plant.calls) == calls + 1
    hass.states.async_set(DISCHARGE, "unavailable", hass.states.get(DISCHARGE).attributes)
    assert await control._async_write(op, control.executor, allowed=True) == "service_failed"
    assert len([row for row in control.log if row["kind"] == "entity_unavailable"]) == len(said) + 1
