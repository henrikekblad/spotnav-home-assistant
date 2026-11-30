"""An entity renamed, removed or replaced while SpotNav's heat control or a heating zone holds something on it
(`heat/control.py` and `heat/zones_control.py`, "which entity"): known by its registry id, a renamed one is opened or
set back under its new id, over a reload and a restart, with everything kept by its id; another device under the old
id is never written for the old one. The renames are real ones in the entity registry; every write goes to a fake."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.spotnav.const import CONF_HEAT, CONF_HEAT_OFFSET_HOME
from custom_components.spotnav.entity_renames import replace_entity_id
from custom_components.spotnav.heat import paths
from custom_components.spotnav.heat.control import HeatControl
from custom_components.spotnav.heat.shadow_rule import BandHour
from custom_components.spotnav.heat.zones_control import ZonesControl
from custom_components.spotnav.runtime import site_controller_for

from .pool_spa_fakes import Devices
from .test_demand_site import pilot_site

pytestmark = [pytest.mark.usefixtures("offline_relay"), pytest.mark.parametrize("expected_lingering_timers", [True])]

OUTDOOR, ROOM = "sensor.ute", "sensor.vardagsrum"
A, B = "switch.sg_a", "switch.sg_b"
NIBE = "number.nibe_heat_offset_s1_47011"
NIBE_A = paths.contact_key(NIBE, paths.KIND_OFFSET, paths.ROLE_LOWER)
FLOOR = "climate.badrum"
S, MIN, H = timedelta(seconds=1), timedelta(minutes=1), timedelta(hours=1)
UNIT = {"unit_of_measurement": "°C", "device_class": "temperature"}
PLATFORMS = {A: ("demo", "a"), B: ("demo", "b"), NIBE: ("nibe_heatpump", "F1155-47011"), FLOOR: ("demo", "golv")}
THERMOSTAT = {
    "temperature": 22.0, "current_temperature": 22.0, "supported_features": 1, "target_temp_step": 0.5,
    "min_temp": 5, "max_temp": 35, "hvac_modes": ["heat", "off"],
}


class Site:
    """The pilot's site with registered fake entities; a look every 30 s with the plan made anew (`action` until `until`)."""

    def __init__(self, hass: HomeAssistant, freezer: Any, entry: Any, devices: Devices, now: Any) -> None:
        self.hass, self.freezer, self.entry, self.devices, self.at = hass, freezer, entry, devices, now
        self.action, self.until = "normal", now
        #: A control made anew from kept state (a restart without a reload), instead of the site's own.
        self.own_heat: HeatControl | None = None
        self.own_zones: ZonesControl | None = None

    @property
    def heat(self) -> HeatControl:
        return self.own_heat or site_controller_for(self.hass, self.entry.entry_id).heat_control  # type: ignore[union-attr]

    @property
    def zones(self) -> ZonesControl:
        return self.own_zones or site_controller_for(self.hass, self.entry.entry_id).zones_control  # type: ignore[union-attr]

    async def look(self) -> None:
        self.freezer.move_to(self.at)
        self.hass.states.async_set(OUTDOOR, "4.0", UNIT, force_update=True)
        self.hass.states.async_set(ROOM, "21.0", UNIT, force_update=True)
        current = self.at.replace(minute=0, second=0, microsecond=0)
        shadow = self.heat.shadow
        shadow.first_plan = shadow.plan = [
            BandHour(current + h * H, self.action if h >= 0 and current + h * H < self.until else "normal", 21.0, "dear_hour", 100.0)
            for h in range(-2, 12)
        ]
        shadow.made_at = self.at
        await self.heat.async_look(self.at)
        await self.zones.async_look(self.at)

    async def go(self, for_: timedelta, step: timedelta = 30 * S) -> None:
        end = self.at + for_
        while self.at < end:
            self.at += step
            await self.look()

    async def hold(self, action: str, held: Any) -> None:
        await self.go(14 * MIN + 30 * S)
        self.action, self.until = action, self.at + 5 * H
        for _ in range(60):
            if held():
                break
            await self.go(30 * S)
        assert held(), (self.devices.calls, self.heat.state, self.heat.reason)
        await self.go(5 * MIN)
        self.devices.calls.clear()

    def rename(self, old: str, new: str) -> None:
        """Home Assistant's rename: the registry entry changes id and the state moves. A call to the old id does
        nothing. SpotNav's own listener then rewrites the settings and reloads the site."""
        state, attributes = self.devices.entities.pop(old)
        self.hass.states.async_remove(old)
        er.async_get(self.hass).async_update_entity(old, new_entity_id=new)
        self.devices.add(new, state, **attributes)

    def remove(self, entity_id: str) -> tuple[str, dict[str, Any]]:
        """The entity is deleted in Home Assistant (its device stays as it is)."""
        kept = self.devices.entities.pop(entity_id)
        self.hass.states.async_remove(entity_id)
        er.async_get(self.hass).async_remove(entity_id)
        return kept

    def written(self, entity_id: str) -> list[Any]:
        return [value for _service, entity, value in self.devices.calls if entity == entity_id]


def _register(hass: HomeAssistant, entity_id: str, unique: str | None = None) -> str:
    platform, own = PLATFORMS[entity_id]
    domain, name = entity_id.split(".", 1)
    made = er.async_get(hass).async_get_or_create(domain, platform, unique or own, suggested_object_id=name)
    assert made.entity_id == entity_id
    return made.id


async def _site(hass: HomeAssistant, freezer: Any, heat: dict[str, Any]) -> Site:
    entry = await pilot_site(hass, freezer)
    devices = Devices(hass)
    for entity_id in PLATFORMS:
        _register(hass, entity_id)
    devices.add(A, "off")
    devices.add(B, "off")
    devices.add(NIBE, "0.0", min=-10.0, max=10.0, step=1.0)
    devices.add(FLOOR, "heat", **THERMOSTAT)
    # A call to an id nothing has is dropped, as in Home Assistant.
    for domain, services in (("switch", ("turn_on", "turn_off")), ("number", ("set_value",)), ("climate", ("set_temperature",))):
        for service in services:
            handle = devices._handler(domain, service)  # noqa: SLF001

            async def tolerant(call: Any, handle: Any = handle) -> None:
                if call.data["entity_id"] in devices.entities:
                    await handle(call)
                else:
                    devices.calls.append(("missing", call.data["entity_id"], None))

            hass.services.async_register(domain, service, tolerant)
    hass.states.async_set(OUTDOOR, "4.0", UNIT)
    hass.states.async_set(ROOM, "21.0", UNIT)
    config = {"outdoor_sensor": OUTDOOR, "indoor_sensors": [ROOM], "control_enabled": True, **heat}
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HEAT: config})
    await hass.async_block_till_done()
    controller = site_controller_for(hass, entry.entry_id)
    assert controller is not None
    now = controller.demand.now().replace(minute=0, second=0, microsecond=0) + H
    return Site(hass, freezer, entry, devices, now - 15 * MIN)


def _pass(site: Site, key: str) -> None:
    site.heat.checks[key] = {"result": "passed", "outcome": "passed", "at": "2026-11-01T00:00:00+00:00"}


RELAY = {"control_path": "relay", "control_entity": A}
SG = {"control_path": "sg_ready", "control_entity": A, "control_entity_b": B}
OFFSET = {"control_path": "offset", "control_entity": NIBE}
ZONE = {"zones": [{"entity_id": FLOOR, "offset_c": 0.0, "control": True}], "control_enabled": False}

CONTACTS = pytest.mark.parametrize(
    ("heat", "contact", "action"),
    [(RELAY, A, "lower"), (SG, A, "lower"), (SG, B, "preheat")],
    ids=["relay_a", "sg_a", "sg_b"],
)


def _held(site: Site, contact: str) -> Any:
    if contact == B:
        return lambda: site.heat.raised and site.heat.pending_b is None
    return lambda: site.heat.held and site.heat.pending is None


# ------------------------------------------------------------------------------------------------ renamed


@CONTACTS
async def test_a_contact_renamed_while_held_closed_is_opened_under_its_new_id(
    hass: HomeAssistant, freezer, expected_lingering_timers: bool, heat: dict[str, Any], contact: str, action: str
) -> None:
    site = await _site(hass, freezer, heat)
    _pass(site, A)
    await site.hold(action, _held(site, contact))
    new = "switch.varmepump_nytt_namn"
    site.rename(contact, new)
    await hass.async_block_till_done()
    assert contact not in str(site.entry.data[CONF_HEAT]) and new in str(site.entry.data[CONF_HEAT])
    # Opened at the reload's stop already, under the new id; nothing was let go.
    assert site.devices.state(new) == "off" and site.written(new) == ["off"]
    site.until = site.at
    await site.go(20 * MIN)
    assert site.devices.state(new) == "off" and not site.heat.held and not site.heat.raised
    assert not {"relay_let_go", "raise_let_go", "found_closed"} & {item["what"] for item in site.heat.log}
    # The check made under the old name is the renamed entity's own.
    assert site.heat.checks[new if contact == A else A]["result"] == "passed" and site.heat.state == "running"


@CONTACTS
async def test_a_contact_renamed_while_spotnav_is_down_is_opened_at_the_next_start(
    hass: HomeAssistant, freezer, expected_lingering_timers: bool, heat: dict[str, Any], contact: str, action: str
) -> None:
    site = await _site(hass, freezer, heat)
    _pass(site, A)
    await site.hold(action, _held(site, contact))
    # Home Assistant is killed while SpotNav holds the contact; the rename is made before SpotNav runs again (its
    # settings follow it, as its listener does).
    kept = json.loads(json.dumps(site.heat._data()))  # noqa: SLF001
    site.heat.halt()
    new = "switch.varmepump_nytt_namn"
    site.rename(contact, new)
    data, _changed = replace_entity_id(dict(site.entry.data), contact, new)
    hass.config_entries.async_update_entry(site.entry, data=data)
    fresh = HeatControl(hass, site.heat.shadow)
    fresh._restore(kept)  # noqa: SLF001
    fresh._loaded = True  # noqa: SLF001
    site.own_heat = fresh
    site.until = site.at
    await site.go(5 * MIN)
    assert site.devices.state(new) == "off" and site.written(new) == ["off"] and site.written(contact) == []
    assert fresh.relay == (new if contact == A else A) and not fresh.held and not fresh.raised
    fresh.halt()


async def test_a_renamed_offset_is_put_back_and_its_own_value_follows(hass: HomeAssistant, freezer, expected_lingering_timers: bool) -> None:
    site = await _site(hass, freezer, OFFSET)
    _pass(site, NIBE_A)
    await site.hold("lower", _held(site, A))
    assert site.devices.state(NIBE) == "-2.0" and site.entry.data[CONF_HEAT_OFFSET_HOME] == {NIBE: 0.0}
    new = "number.varmekurva"
    site.rename(NIBE, new)
    await hass.async_block_till_done()
    assert site.devices.state(new) == "0.0" and site.entry.data[CONF_HEAT_OFFSET_HOME] == {new: 0.0}
    site.until = site.at
    await site.go(20 * MIN)
    assert site.devices.state(new) == "0.0" and site.entry.data[CONF_HEAT_OFFSET_HOME] == {new: 0.0}
    assert site.heat.offset_home is None and not site.heat.held and site.heat.snapshots == {}
    key = paths.contact_key(new, paths.KIND_OFFSET, paths.ROLE_LOWER)
    assert site.heat.checks[key]["result"] == "passed" and site.heat.relay == key


async def test_an_offset_renamed_while_nothing_is_held_keeps_its_own_value(hass: HomeAssistant, freezer, expected_lingering_timers: bool) -> None:
    site = await _site(hass, freezer, OFFSET)
    _pass(site, NIBE_A)
    await site.go(5 * MIN)
    # Someone lowered it by hand while Home Assistant was down, say: the card asks about it.
    site.heat._offset_seen.clear()  # noqa: SLF001
    site.devices.set(NIBE, "-3.0")
    await site.go(MIN)
    assert site.heat.offset_home == {"entity_id": NIBE, "value": -3.0, "home": 0.0}
    new = "number.varmekurva"
    site.rename(NIBE, new)
    await hass.async_block_till_done()
    await site.go(5 * MIN)
    # Not taken as the household's own under the new name: the question stands.
    assert site.entry.data[CONF_HEAT_OFFSET_HOME] == {new: 0.0}
    assert site.heat.offset_home == {"entity_id": new, "value": -3.0, "home": 0.0}


async def test_what_is_kept_by_the_sg_ready_api_s_entities_moves_with_them(hass: HomeAssistant, freezer, expected_lingering_timers: bool) -> None:
    site = await _site(hass, freezer, RELAY)
    control = site.heat
    await site.go(MIN)
    control.activation = {"entity": B, "mode": NIBE}
    from custom_components.spotnav.heat.control import Late  # noqa: PLC0415 - only the fixed control has it

    control.late[NIBE_A] = Late(site.at)
    control._note_refs()  # noqa: SLF001
    assert set(control.refs) == {A, B, NIBE}
    for old, new in ((B, "switch.api"), (NIBE, "number.sg_mode")):
        state, attributes = site.devices.entities.pop(old)
        hass.states.async_remove(old)
        er.async_get(hass).async_update_entity(old, new_entity_id=new)
        site.devices.add(new, state, **attributes)
    control._follow(site.at)  # noqa: SLF001
    assert control.activation == {"entity": "switch.api", "mode": "number.sg_mode"}
    assert list(control.late) == [paths.contact_key("number.sg_mode", paths.KIND_OFFSET, paths.ROLE_LOWER)]
    assert set(control.refs) == {A, "switch.api", "number.sg_mode"} and control._data()["refs"] == control.refs  # noqa: SLF001


async def test_state_kept_without_registry_ids_is_the_entity_of_its_id(hass: HomeAssistant, freezer, expected_lingering_timers: bool) -> None:
    site = await _site(hass, freezer, RELAY)
    _pass(site, A)
    await site.hold("lower", _held(site, A))
    # As 3.0.0b10 kept it: no registry ids.
    kept = json.loads(json.dumps(site.heat._data()))  # noqa: SLF001
    del kept["refs"]
    site.heat.halt()
    fresh = HeatControl(hass, site.heat.shadow)
    fresh._restore(kept)  # noqa: SLF001
    fresh._loaded = True  # noqa: SLF001
    site.own_heat = fresh
    assert fresh.refs == {}
    site.until = site.at
    await site.go(MIN)
    assert site.devices.state(A) == "off" and fresh.refs == {A: er.async_get(hass).async_get(A).id}  # type: ignore[union-attr]
    fresh.halt()


# ------------------------------------------------------------------------------------------------ removed or replaced


async def test_another_device_under_the_old_id_is_never_written_for_the_old_one(hass: HomeAssistant, freezer, expected_lingering_timers: bool) -> None:
    site = await _site(hass, freezer, RELAY)
    _pass(site, A)
    await site.hold("lower", _held(site, A))
    # The relay's entity is deleted and another device gets its id; that one is on by itself.
    site.remove(A)
    _register(hass, A, "another")
    site.devices.add(A, "on")
    site.until = site.at
    await site.go(20 * MIN)
    control = site.heat
    assert site.written(A) == [] and site.devices.state(A) == "on" and not control.held
    assert "relay_let_go" in [item["what"] for item in control.log]
    # The new device is none SpotNav has checked, and what it found closed there is someone else's.
    assert A not in control.checks and control.relay == A and control.reason == "relay_closed"
    assert control.refs[A] == er.async_get(hass).async_get(A).id  # type: ignore[union-attr]


async def test_a_contact_deleted_while_held_is_opened_if_it_comes_back_closed(hass: HomeAssistant, freezer, expected_lingering_timers: bool) -> None:
    site = await _site(hass, freezer, RELAY)
    _pass(site, A)
    await site.hold("lower", _held(site, A))
    registry_id = er.async_get(hass).async_get(A).id  # type: ignore[union-attr]
    state, attributes = site.remove(A)
    site.until = site.at
    await site.go(20 * MIN)
    control = site.heat
    assert not control.held and site.devices.calls == [] and control.reason == "relay_unavailable"
    # Its integration adds it again: Home Assistant gives it its registry id back, and it is still closed.
    assert _register(hass, A) == registry_id
    site.devices.add(A, state, **attributes)
    await site.go(2 * MIN)
    assert site.written(A) == ["off"] and site.devices.state(A) == "off"


# ------------------------------------------------------------------------------------------------ the zones


def _zone_held(site: Site) -> Any:
    return lambda: FLOOR in site.zones.zones and site.zones.zones[FLOOR].written_c is not None and site.zones.zones[FLOOR].pending is None


async def test_a_thermostat_renamed_while_lowered_is_set_back_under_its_new_id(hass: HomeAssistant, freezer, expected_lingering_timers: bool) -> None:
    site = await _site(hass, freezer, ZONE)
    await site.hold("lower", _zone_held(site))
    assert site.devices.attr(FLOOR, "temperature") == 21.0
    new = "climate.golvet"
    site.rename(FLOOR, new)
    await hass.async_block_till_done()
    # Set back at the reload's stop already, under the new id.
    assert site.devices.attr(new, "temperature") == 22.0 and site.written(new) == [22.0]
    site.until = site.at
    await site.go(20 * MIN)
    zones = site.zones.zones
    assert list(zones) == [new] and zones[new].home_c == 22.0 and zones[new].written_c is None
    assert zones[new].registry_id == er.async_get(hass).async_get(new).id  # type: ignore[union-attr]
    assert site.devices.attr(new, "temperature") == 22.0


async def test_a_thermostat_renamed_while_spotnav_is_down_is_set_back_at_the_next_start(hass: HomeAssistant, freezer, expected_lingering_timers: bool) -> None:
    site = await _site(hass, freezer, ZONE)
    await site.hold("lower", _zone_held(site))
    site.zones.kw[FLOOR] = 0.4
    kept = json.loads(json.dumps(site.zones.stored()))
    assert kept["zones"][FLOOR]["registry_id"] == er.async_get(hass).async_get(FLOOR).id  # type: ignore[union-attr]
    site.zones.halt()
    new = "climate.golvet"
    site.rename(FLOOR, new)
    data, _changed = replace_entity_id(dict(site.entry.data), FLOOR, new)
    hass.config_entries.async_update_entry(site.entry, data=data)
    fresh = ZonesControl(hass, site.heat.shadow, site.heat)
    fresh.restore(kept)
    fresh.kw = {FLOOR: 0.4}
    fresh._started = True  # noqa: SLF001
    site.own_zones = fresh
    site.until = site.at
    await site.go(5 * MIN)
    assert site.written(new) == [22.0] and site.written(FLOOR) == [] and site.devices.attr(new, "temperature") == 22.0
    assert list(fresh.zones) == [new] and fresh.zones[new].home_c == 22.0
    fresh.halt()


async def test_another_thermostat_under_the_old_id_is_never_set_back_for_the_old_one(hass: HomeAssistant, freezer, expected_lingering_timers: bool) -> None:
    site = await _site(hass, freezer, ZONE)
    await site.hold("lower", _zone_held(site))
    registry_id = site.zones.zones[FLOOR].registry_id
    # The thermostat's entity is deleted and another thermostat gets its id, set to 21 by its own household.
    site.remove(FLOOR)
    _register(hass, FLOOR, "another")
    site.devices.add(FLOOR, "heat", **{**THERMOSTAT, "temperature": 21.0})
    site.until = site.at
    await site.go(20 * MIN)
    zones = site.zones.zones
    # Its 21 is its own value, never SpotNav's to set "back" to 22: it is a zone of its own, lowered from 21 by the
    # plan's running hour. The old one is kept apart, unreachable.
    assert 22.0 not in site.written(FLOOR) and zones[FLOOR].home_c == 21.0
    assert zones[f"climate.{registry_id}"].written_c == 21.0 and zones[f"climate.{registry_id}"].home_c == 22.0
    # Forgotten after a day gone.
    await site.go(25 * H, 30 * MIN)
    assert list(site.zones.zones) == [FLOOR] and 22.0 not in site.written(FLOOR)
    assert site.zones.zones[FLOOR].home_c == 21.0 and site.devices.attr(FLOOR, "temperature") == 21.0


async def test_zone_state_kept_without_a_registry_id_is_the_thermostat_of_its_id(hass: HomeAssistant, freezer, expected_lingering_timers: bool) -> None:
    site = await _site(hass, freezer, ZONE)
    await site.hold("lower", _zone_held(site))
    kept = json.loads(json.dumps(site.zones.stored()))
    del kept["zones"][FLOOR]["registry_id"]
    site.zones.halt()
    fresh = ZonesControl(hass, site.heat.shadow, site.heat)
    fresh.restore(kept)
    fresh._started = True  # noqa: SLF001
    site.own_zones = fresh
    site.until = site.at
    await site.go(5 * MIN)
    assert site.written(FLOOR) == [22.0] and fresh.zones[FLOOR].registry_id == er.async_get(hass).async_get(FLOOR).id  # type: ignore[union-attr]
    fresh.halt()


# ------------------------------------------------------------------------------------------------ what could go wrong


async def test_a_renamed_offset_is_followed_though_the_site_s_entry_cannot_be_written_at_first(
    hass: HomeAssistant, freezer, expected_lingering_timers: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from homeassistant.exceptions import HomeAssistantError  # noqa: PLC0415

    site = await _site(hass, freezer, OFFSET)
    _pass(site, NIBE_A)
    await site.hold("lower", _held(site, A))
    kept = json.loads(json.dumps(site.heat._data()))  # noqa: SLF001
    site.heat.halt()
    new = "number.varmekurva"
    site.rename(NIBE, new)
    data, _changed = replace_entity_id(dict(site.entry.data), NIBE, new)
    hass.config_entries.async_update_entry(site.entry, data=data)
    fresh = HeatControl(hass, site.heat.shadow)
    fresh._restore(kept)  # noqa: SLF001
    fresh._loaded = True  # noqa: SLF001
    site.own_heat = fresh
    real, failed = hass.config_entries.async_update_entry, []

    def once(entry: Any, **changed: Any) -> Any:
        if not failed and new in (changed.get("data") or {}).get(CONF_HEAT_OFFSET_HOME, {}):
            failed.append(True)
            raise HomeAssistantError("the entry cannot be written now")
        return real(entry, **changed)

    monkeypatch.setattr(hass.config_entries, "async_update_entry", once)
    site.until = site.at
    await site.go(5 * MIN)
    # Followed all the same: put back under the new id, never let go under the old one; its own value moved at a
    # later look.
    assert failed and site.written(new) == [0.0] and site.devices.state(new) == "0.0" and not fresh.held
    assert site.entry.data[CONF_HEAT_OFFSET_HOME] == {new: 0.0} and fresh.offset_home is None
    fresh.halt()


async def test_an_offset_deleted_while_lowered_leaves_no_own_value_under_a_made_up_id(
    hass: HomeAssistant, freezer, expected_lingering_timers: bool
) -> None:
    site = await _site(hass, freezer, OFFSET)
    _pass(site, NIBE_A)
    await site.hold("lower", _held(site, A))
    site.remove(NIBE)
    site.until = site.at
    await site.go(5 * MIN)
    assert site.entry.data[CONF_HEAT_OFFSET_HOME] == {} and site.devices.calls == [] and not site.heat.held
    # Another number under the old id is read anew: its value is its own.
    _register(hass, NIBE, "another")
    site.devices.add(NIBE, "-1.0", min=-10.0, max=10.0, step=1.0)
    await site.go(5 * MIN)
    assert site.entry.data[CONF_HEAT_OFFSET_HOME] == {NIBE: -1.0} and site.written(NIBE) == []


async def test_a_zone_kept_under_a_made_up_id_without_its_registry_id_is_forgotten_after_a_day(
    hass: HomeAssistant, freezer, expected_lingering_timers: bool
) -> None:
    # As an older version writes the store back: the made-up id of a thermostat that was deleted, without the
    # registry id that says so.
    site = await _site(hass, freezer, ZONE)
    await site.go(MIN)
    made_up = "climate.52c0abb6c58ce20d98ae46c46f63f289"
    kept = {"zones": {made_up: {"home_c": 22.0, "written_c": 21.0, "action": "lower"}}}
    site.zones.halt()
    fresh = ZonesControl(hass, site.heat.shadow, site.heat)
    fresh.restore(kept)
    fresh._started = True  # noqa: SLF001
    site.own_zones = fresh
    await site.go(23 * H, 30 * MIN)
    assert made_up in fresh.zones
    await site.go(2 * H, 30 * MIN)
    assert made_up not in fresh.zones and site.devices.calls == []
    fresh.halt()


async def test_the_day_a_replaced_thermostat_has_been_gone_is_kept_over_a_restart(
    hass: HomeAssistant, freezer, expected_lingering_timers: bool
) -> None:
    site = await _site(hass, freezer, ZONE)
    await site.hold("lower", _zone_held(site))
    registry_id = er.async_get(hass).async_get(FLOOR).id  # type: ignore[union-attr]
    site.remove(FLOOR)
    _register(hass, FLOOR, "another")
    site.devices.add(FLOOR, "heat", **{**THERMOSTAT, "temperature": 21.0})
    site.until = site.at
    await site.go(20 * H, 30 * MIN)
    made_up = f"climate.{registry_id}"
    assert made_up in site.zones.zones
    kept = json.loads(json.dumps(site.zones.stored()))
    site.zones.halt()
    fresh = ZonesControl(hass, site.heat.shadow, site.heat)
    fresh.restore(kept)
    fresh._started = True  # noqa: SLF001
    site.own_zones = fresh
    await site.go(5 * H, 30 * MIN)
    assert made_up not in fresh.zones
    fresh.halt()
