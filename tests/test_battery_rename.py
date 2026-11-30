"""An entity renamed while SpotNav holds it is followed by its unique id (`battery/control/follow.py`): the hand-back
writes the entity that is there. Only the very same registry entry is followed; an entity of another plant or another
config entry is never written. A store from before the unique ids were kept still loads and is handed back. The plant
is a fake: its entities are states and services in the test's Home Assistant."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav.battery.control import BatteryControl, follow, store_key
from custom_components.spotnav.battery.executor import ExecState, Executor
from custom_components.spotnav.battery.executor.state import LateRow
from custom_components.spotnav.battery.ledger import Ledger
from tests.battery_control_fakes import LIMIT_HOLD_CONTROL, T0
from tests.test_battery_control import (
    CHARGE,
    DISCHARGE,
    EXPORT,
    MODE,
    SWITCH,
    _export_limit,
    _looks,
    _site,
    _started,
)

pytestmark = pytest.mark.usefixtures("offline_relay")

NEW = "number.sigen_plant_charging_limit_renamed"


def _honest_numbers(hass: HomeAssistant, plant: Any) -> None:
    """As Home Assistant: a `number.set_value` that names an entity which is not there writes nothing, raises nothing."""
    original = plant._handler("number", "set_value")

    async def set_value(call: ServiceCall) -> None:
        if hass.states.get(call.data["entity_id"]) is None:
            plant.calls.append(("number", "set_value", dict(call.data)))
            return
        await original(call)

    hass.services.async_register("number", "set_value", set_value)


def _rename(hass: HomeAssistant, old: str, new: str) -> None:
    """The person renames the entity: the registry keeps its unique id, the old id has no state, the new one shows it."""
    state = hass.states.get(old)
    er.async_get(hass).async_update_entity(old, new_entity_id=new)
    hass.states.async_remove(old)
    hass.states.async_set(new, state.state, dict(state.attributes))


def _number_writes(plant: Any, since: int = 0) -> list[tuple[str, float]]:
    return [(call[2]["entity_id"], call[2]["value"]) for call in plant.calls[since:] if call[0] == "number"]


async def _holding(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]):
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    plan: dict[str, Any] = {"slot": ("hold", 0.0, None)}
    control = await _started(hass, site, controller, plan_source=lambda _now: plan["slot"])
    now = await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active" and hass.states.get(CHARGE).state == "0"
    _honest_numbers(hass, plant)
    return site, controller, plant, control, plan, now


async def test_a_limit_renamed_while_held_is_handed_back_under_its_new_id(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant, control, plan, now = await _holding(hass, monkeypatch, hass_storage)
    stored = hass_storage[store_key(site.entry_id)]["data"][follow.ENTITY_UIDS]
    assert stored[CHARGE] == ["number", "sigen", "ENTRY_sigen_plant_plant_ess_max_charging_limit", "ENTRY"]
    _rename(hass, CHARGE, NEW)
    calls = len(plant.calls)
    plan["slot"] = None
    await _looks(control, now, 8)
    assert _number_writes(plant, calls) == [(NEW, 20.6)], "never the id that is gone"
    assert hass.states.get(NEW).state == "20.6" and hass.states.get(SWITCH).state == "off"
    assert control.executor.state.phase == "idle" and not control.executor.state.holds_snapshot
    assert [(row["was"], row["reason"]) for row in control.log if row["kind"] == "renamed"] == [(CHARGE, NEW)]
    assert follow.ENTITY_UIDS not in hass_storage[store_key(site.entry_id)]["data"], "nothing is held: nothing kept"


async def test_a_limit_renamed_while_home_assistant_was_down_is_handed_back_at_the_start(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant, _control, _plan, _now = await _holding(hass, monkeypatch, hass_storage)
    _rename(hass, CHARGE, NEW)
    plant.obeys = False  # the fake's own power reading names the old id
    calls = len(plant.calls)
    again = BatteryControl(hass, controller, plan_source=lambda _now: None)
    await again.async_start()
    assert _number_writes(plant, calls) == [(NEW, 20.6)]
    assert hass.states.get(NEW).state == "20.6" and not again.executor.state.holds_snapshot


async def test_a_snapshot_stored_before_the_unique_ids_were_kept_is_handed_back_and_then_followed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant, _control, _plan, _now = await _holding(hass, monkeypatch, hass_storage)
    data = hass_storage[store_key(site.entry_id)]["data"]
    del data[follow.ENTITY_UIDS]  # as an older version stored it
    plant.hangs = True
    again = BatteryControl(hass, controller, plan_source=lambda _now: None)
    from tests import battery_patch  # noqa: PLC0415

    battery_patch.patch(monkeypatch, "CALL_TIMEOUT_S", 0.05)
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 0.2)
    battery_patch.patch(monkeypatch, "HAND_BACK_LOOK_S", 0.02)
    await again.async_start()
    assert again.executor.state.holds_snapshot and again._uids[CHARGE][2].endswith("ess_max_charging_limit")
    # Noted as it was met: a rename from now on is followed.
    plant.hangs = False
    _rename(hass, CHARGE, NEW)
    calls = len(plant.calls)
    await _looks(again, dt_util.now() + timedelta(minutes=20), 8)
    assert (NEW, 20.6) in _number_writes(plant, calls) and not again.executor.state.holds_snapshot
    assert all(entity_id != CHARGE for entity_id, _value in _number_writes(plant, calls))


def _second_plant(hass: HomeAssistant) -> dict[str, str]:
    """Another plant of the brand, its own config entry and device, with every control of the first one's kind."""
    other = MockConfigEntry(domain="sigen", entry_id="OTHER")
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("sigen", "plant2")}, name="Sigen Plant 2"
    )
    registry = er.async_get(hass)
    made: dict[str, str] = {}
    for first in er.async_entries_for_config_entry(registry, "ENTRY"):
        domain = first.entity_id.split(".", 1)[0]
        entry = registry.async_get_or_create(
            domain, "sigen", first.unique_id.replace("ENTRY", "OTHER", 1), device_id=device.id, config_entry=other,
            suggested_object_id=first.entity_id.split(".", 1)[1] + "_2",
        )
        state = hass.states.get(first.entity_id)
        if state is not None:
            hass.states.async_set(entry.entity_id, state.state, dict(state.attributes))
        made[first.entity_id] = entry.entity_id
    return made


async def test_another_plant_chosen_while_the_first_is_held_is_never_written_and_the_first_is_handed_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant, control, plan, now = await _holding(hass, monkeypatch, hass_storage)
    second = _second_plant(hass)
    # The second plant reads as one nobody holds, with the very values the first was found at.
    hass.states.async_set(second[CHARGE], "unknown", dict(hass.states.get(CHARGE).attributes))
    hass.states.async_set(second[SWITCH], "off")
    hass.states.async_set(second[MODE], "unavailable")
    # The site's settings now name the second plant's battery, as after a reload with the first still held.
    battery = controller.config["battery_aggregate_power_entity"]
    monkeypatch.setitem(controller.config, "battery_aggregate_power_entity", second[battery])
    plant.obeys = False
    calls = len(plant.calls)
    again = BatteryControl(hass, controller, plan_source=lambda _now: None)
    await again.async_start()
    await _looks(again, dt_util.now() + timedelta(minutes=1), 6)
    written = [call[2]["entity_id"] for call in plant.calls[calls:]]
    assert written and not set(written) & set(second.values()), "nothing of the other plant is written"
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(CHARGE).state == "20.6", "the first is handed back"
    assert hass.states.get(second[CHARGE]).state == "unknown" and hass.states.get(second[SWITCH]).state == "off"
    assert not again.executor.state.holds_snapshot


async def test_only_the_same_registry_entry_of_the_same_config_entry_is_followed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant, control, plan, now = await _holding(hass, monkeypatch, hass_storage)
    second = _second_plant(hass)
    # A stored row that names the other plant's entry (storage is untrusted), and one whose entity is gone.
    control._uids[CHARGE] = ["number", "sigen", "OTHER_sigen_plant_plant_ess_max_charging_limit", "ENTRY"]
    control._uids[DISCHARGE] = ["number", "sigen", "no_such_unique_id", "ENTRY"]
    calls = len(plant.calls)
    plan["slot"] = None
    await _looks(control, now, 8)
    assert _number_writes(plant, calls) == [(CHARGE, 20.6)] and hass.states.get(second[CHARGE]).state == "0"
    assert not [row for row in control.log if row["kind"] == "renamed"]


async def test_an_export_limit_renamed_while_it_is_held_at_0_is_handed_back_under_its_new_id(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    _export_limit(hass)
    sell = {"now": -12.0}
    control = await _started(hass, site, controller, plan_source=lambda _now: None, sell_source=lambda _now: sell["now"])
    now = await _looks(control, dt_util.now(), 4)
    assert hass.states.get(EXPORT).state == "0" and control.export_executor.state.phase == "active"
    _honest_numbers(hass, plant)
    renamed = "number.sigen_plant_export_renamed"
    _rename(hass, EXPORT, renamed)
    calls = len(plant.calls)
    sell["now"] = 3.0
    await _looks(control, now + timedelta(minutes=5), 6)
    assert _number_writes(plant, calls) == [(renamed, 11.5)] and hass.states.get(renamed).state == "11.5"
    assert control.export_executor.state.phase == "idle"


def test_what_is_watched_after_a_hand_back_follows_the_rename_too() -> None:
    until = T0 + timedelta(hours=1)
    state = ExecState(
        entities={"discharge_limit": "number.a", "remote_ems": "switch.b"},
        late={"charge_limit": LateRow("5", 5.0, 0.0, "number.c", T0, until)},
        settle={"discharge_limit": ("23.04", 23.04, 0.0, "number.a")},
    )
    ledger = Ledger()
    ledger.intend("number.a", 0.0, T0)
    executor = Executor(LIMIT_HOLD_CONTROL, ledger, state=state)
    assert executor.held_entities() == ("number.a", "switch.b", "number.c")
    assert executor.follow_rename("number.a", "number.z") and not executor.follow_rename("number.q", "number.y")
    assert executor.state.entities == {"discharge_limit": "number.z", "remote_ems": "switch.b"}
    assert executor.state.settle["discharge_limit"][3] == "number.z"
    assert ledger.claim("number.a") is None and ledger.claim("number.z").entity_id == "number.z"
    assert executor.follow_rename("number.c", "number.d") and executor.state.late["charge_limit"].entity_id == "number.d"


def test_stored_rows_that_are_broken_are_dropped() -> None:
    assert follow.load({"number.a": ["number", "x", "uid", "E"], "number.b": ["number", "x"], 3: [], "c": "d"}) == {
        "number.a": ["number", "x", "uid", "E"]
    }
    assert follow.load(None) == {} and follow.load([]) == {}


async def test_an_export_limit_renamed_while_the_site_was_not_loaded_is_handed_back_at_the_start(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """The battery's own restart hand-back looks at the registry before the export limit's executor is made from the
    store: the export limit's row must still be there when its own hand-back runs."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    _export_limit(hass)
    control = await _started(hass, site, controller, plan_source=lambda _now: None, sell_source=lambda _now: -12.0)
    await _looks(control, dt_util.now(), 4)
    assert hass.states.get(EXPORT).state == "0" and control.export_executor.state.phase == "active"
    assert EXPORT in hass_storage[store_key(site.entry_id)]["data"][follow.ENTITY_UIDS]
    _honest_numbers(hass, plant)
    renamed = "number.sigen_plant_export_renamed"
    _rename(hass, EXPORT, renamed)
    from tests import battery_patch  # noqa: PLC0415

    battery_patch.patch(monkeypatch, "STARTUP_WAIT_S", 0.05)  # without its row, the old id would be waited for
    battery_patch.patch(monkeypatch, "STARTUP_LOOK_S", 0.01)
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 0.3)
    battery_patch.patch(monkeypatch, "HAND_BACK_LOOK_S", 0.02)
    calls = len(plant.calls)
    again = BatteryControl(hass, controller, plan_source=lambda _now: None, sell_source=lambda _now: 3.0)
    await again.async_start()
    assert _number_writes(plant, calls) == [(renamed, 11.5)], "never the id that is gone"
    assert hass.states.get(renamed).state == "11.5" and not again.export_executor.state.holds_snapshot
