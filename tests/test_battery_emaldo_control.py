"""An Emaldo Power Core under Local control for Emaldo (driver role 0.5.5 or later): the override table SpotNav writes
(`emaldo_table.py`), its read-back over MQTT (`emaldo_mqtt.py`) and the recipe (`commands.EMALDO_LOCAL_CONTROL`)."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav.battery import emaldo_mqtt, emaldo_table
from custom_components.spotnav.battery.commands import (
    EMALDO_LOCAL_CONTROL,
    control_for,
    fixed_rate_kw,
    hardware_test_first,
)
from custom_components.spotnav.battery.control.hardware_run import HardwareRun
from custom_components.spotnav.battery.emaldo_table import (
    CHARGE,
    CLEAR,
    COVER,
    COVER_DAILY,
    HOLD,
    LEASE_S,
    NEUTRAL,
    OTHER,
    QUARTER_S,
    SALE,
    TAIL_S,
    clock_agrees,
    decode,
    one_shot,
    payload,
    reason_slot,
    slot_index,
    version_ok,
)
from custom_components.spotnav.battery.executor import Executor, RoleRead
from custom_components.spotnav.battery.facts import BatteryFacts, Management
from tests.battery_control_fakes import T0, FakeBattery, events, run, written

STOCKHOLM = ZoneInfo("Europe/Stockholm")
GUARDS_OK = {"box_role": "driver", "box_version": "ok", "box_writes": "on", "box_clock": "ok", "box_baseline": "ok"}
STATES = {"override": COVER_DAILY, **GUARDS_OK}


@dataclass
class Box(FakeBattery):
    """A Power Core in `auto` as SpotNav reads it through the mirror: the override role reads the table the box
    published (it takes every table it is sent and answers `ok`), the guards their readings. With its daily cover
    table it covers the house; a hold idles; a charge runs at its own charge limit; a sale at its discharge limit;
    an empty table idles."""

    house_kw: float = 2.0
    charge_limit_kw: float | None = 3.0
    discharge_limit_kw: float = 3.0
    mode: str = "auto"
    #: The box's `override_default` is 101: an empty table covers the house.
    default_cover: bool = False
    #: Tables the box was sent (the values, in order).
    tables: list[str] = field(default_factory=list)

    def reads(self) -> dict[str, RoleRead]:
        return {
            role.name: RoleRead(
                entity_id="sensor.emaldo_power_core_optimizer", state=self.states.get(role.name), found=True,
                enabled=True, device_id="DEVICE",
            )
            for role in self.control.roles
        }

    def _apply(self, op: Any) -> bool:
        self.writes.append(op)
        if op.role in self.raises or op.role in self.times_out:
            return False
        if op.role in self.drops:
            return True
        self.tables.append(str(op.value))
        self.states[op.role] = str(op.value)
        return True

    def management(self) -> Management:
        state = "free" if self.mode == "auto" else "self_managed"
        return Management(state, "self_consumption" if state == "free" else f"driver policy:{self.mode}",
                          {"driver policy": self.mode})

    def power_kw(self, action: str | None = None, rate_kw: float = 0.0) -> float:
        if not self.obeys:
            return self.idle_kw
        table = self.states["override"]
        if table == COVER_DAILY or (table == CLEAR and self.default_cover):
            return -min(self.house_kw, self.discharge_limit_kw)
        if table == CHARGE:
            return self.charge_limit_kw or 0.0
        if table == SALE:
            return -self.discharge_limit_kw
        return 0.0

    def facts(self, power_kw: float) -> BatteryFacts:
        return replace(super().facts(power_kw), firmware="0.6.0", inverter_charge_kw=self.charge_limit_kw)


def _plant(**kwargs: Any) -> tuple[Executor, Box]:
    return Executor(EMALDO_LOCAL_CONTROL), Box(EMALDO_LOCAL_CONTROL, dict(STATES), idle_kw=-2.0, **kwargs)


# --- the table -------------------------------------------------------------------------------------------------------


def _ts(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=STOCKHOLM).timestamp()


@pytest.mark.parametrize(
    "at, run_quarters",
    [
        # 10:02: until 10:32, the action ends at 10:15 (the last boundary 3 min before until): one quarter.
        ("2026-12-04T10:02:00", ["10:00"]),
        # 10:04: until 10:34, ends at 10:30: two quarters.
        ("2026-12-04T10:04:00", ["10:00", "10:15"]),
        ("2026-12-04T10:14:59", ["10:00", "10:15"]),
    ],
)
def test_a_one_shot_table_ends_its_action_at_a_boundary_well_before_its_deadline(at: str, run_quarters: list[str]) -> None:
    now = _ts(at)
    table = one_shot(CHARGE, now, STOCKHOLM)
    assert table["repeat"] is False and table["until"] == int(now) + LEASE_S
    marked = [index for index, byte in enumerate(table["slots"]) if byte != NEUTRAL]
    assert [f"{index // 4:02d}:{index % 4 * 15:02d}" for index in marked] == run_quarters
    assert all(table["slots"][index] == 100 for index in marked) and len(table["slots"]) == 96
    end = max(datetime.fromisoformat(f"2026-12-04T{run_quarters[-1]}:00").replace(tzinfo=STOCKHOLM).timestamp()
              + QUARTER_S, now)
    # The box drives the neutral quarters after the run at 0 W for at least TAIL_S before the deadline clears it.
    assert table["until"] - end >= TAIL_S
    # While SpotNav renews every RENEW_S, the run always reaches past the next renewal.
    assert end - now > emaldo_table.RENEW_S


def test_a_table_written_before_midnight_runs_into_tomorrows_first_quarter() -> None:
    table = one_shot(HOLD, _ts("2026-12-04T23:50:00"), STOCKHOLM)
    assert [index for index, byte in enumerate(table["slots"]) if byte != NEUTRAL] == [0, 95]
    assert decode(table, _ts("2026-12-04T23:51:00")) == HOLD


def test_on_the_autumn_dst_night_the_slots_follow_local_quarters() -> None:
    # 2026-10-25 02:30 CEST, then 02:30 CET again: the box's `localtime_r` and HA's local time agree.
    first = datetime(2026, 10, 25, 0, 30, tzinfo=ZoneInfo("UTC")).timestamp()
    assert slot_index(first, STOCKHOLM) == slot_index(first + 3600, STOCKHOLM) == 10
    table = one_shot(CHARGE, first + 3600 + 300, STOCKHOLM)
    assert [index for index, byte in enumerate(table["slots"]) if byte != NEUTRAL] == [10, 11]


def test_the_payloads_never_carry_the_persons_high_or_low() -> None:
    assert payload(COVER_DAILY, 0, STOCKHOLM) == {"slots": [COVER] * 96, "repeat": True}
    assert payload(CLEAR, 0, STOCKHOLM) == {"slots": []}
    for value in (HOLD, CHARGE, SALE):
        assert set(payload(value, _ts("2026-12-04T10:04:00"), STOCKHOLM)) == {"slots", "repeat", "until"}
    with pytest.raises(ValueError, match="no table"):
        payload(OTHER, 0, STOCKHOLM)


def test_a_published_table_decodes_to_the_value_and_anything_else_is_another_writers() -> None:
    now = _ts("2026-12-04T10:04:00")
    for value, byte in ((HOLD, 0x00), (CHARGE, 100), (SALE, 0xFF)):
        table = one_shot(value, now, STOCKHOLM)
        assert table["slots"].count(byte) == 2 and decode(table, now + 60) == value
        # Past its deadline it is the lease's fallback, whatever the slots say.
        assert decode(table, table["until"]) == CLEAR
    assert decode({"slots": [], "repeat": False, "until": 0}, now) == CLEAR
    assert decode({"slots": [COVER] * 96, "repeat": True, "until": 0}, now) == COVER_DAILY
    mixed = [COVER] * 96
    mixed[40] = 100
    assert decode({"slots": mixed, "repeat": True}, now) == OTHER
    future = int(now) + 600
    two_runs = [NEUTRAL] * 96
    two_runs[40] = two_runs[50] = 100
    assert decode({"slots": two_runs, "repeat": False, "until": future}, now) == OTHER
    long_run = [NEUTRAL] * 96
    long_run[40:43] = [100, 100, 100]
    assert decode({"slots": long_run, "repeat": False, "until": future}, now) == OTHER
    other_byte = [NEUTRAL] * 96
    other_byte[40] = 80
    assert decode({"slots": other_byte, "repeat": False, "until": future}, now) == OTHER
    assert decode({"slots": one_shot(CHARGE, now, STOCKHOLM)["slots"], "repeat": False}, now) == OTHER
    assert decode({"slots": [NEUTRAL] * 95, "repeat": True}, now) == OTHER
    assert decode({"slots": "x"}, now) is None and decode(None, now) is None
    assert decode({"slots": [300] * 96, "repeat": True}, now) is None


def test_the_box_s_quarter_must_be_has_and_apply_its_own_table() -> None:
    now = _ts("2026-12-04T10:07:00")
    table = {"slots": [COVER] * 96, "repeat": True}
    assert reason_slot("mode=selfuse; slot[40]=0x65; soc=50.0%") == (40, COVER)
    assert clock_agrees("mode=selfuse; slot[40]=0x65; soc=50.0%", table, now, STOCKHOLM)
    assert not clock_agrees("mode=selfuse; slot[41]=0x65; soc=50.0%", table, now, STOCKHOLM)
    assert not clock_agrees("mode=selfuse; slot[40]=0x64; soc=50.0%", table, now, STOCKHOLM)
    assert not clock_agrees("mode=auto; soc=50.0%", table, now, STOCKHOLM)
    # Within a minute of a boundary the quarter on either side is the box's tick, not its clock.
    edge = _ts("2026-12-04T10:14:30")
    assert clock_agrees("mode=selfuse; slot[41]=0x65;", table, edge, STOCKHOLM)
    assert not clock_agrees("mode=selfuse; slot[39]=0x65;", table, edge, STOCKHOLM)


def test_only_a_driver_of_0_5_5_or_later_is_steered() -> None:
    assert version_ok("0.5.5") and version_ok("0.6.0") and version_ok("1.0")
    assert not version_ok("0.5.4") and not version_ok("0.5.5-rc1") and not version_ok(None) and not version_ok(" ")


# --- the recipe ------------------------------------------------------------------------------------------------------


def test_the_recipe_writes_one_table_role_and_waits_for_a_hardware_test() -> None:
    control = EMALDO_LOCAL_CONTROL
    assert control_for("emaldo_local") is control and hardware_test_first("emaldo_local")
    assert control.wanted("hold", 3.0)["override"] == HOLD
    assert control.wanted("grid_charge", 3.0)["override"] == CHARGE
    assert control.wanted("export_discharge", 3.0)["override"] == SALE
    assert control.wanted("discharge_house", 3.0) == {"override": "<snapshot>"}
    assert control.wanted("self_consume", 3.0) == {"override": "<snapshot>"}
    assert control.command_role == "override" and control.sale_step and control.deadman_must_pass
    assert control.expiry.kind == "device_lease" and control.expiry.window_s == LEASE_S
    assert control.expiry.fallback_values == (("override", CLEAR),) and control.expiry.renew_s == 300
    assert control.fixed_charge and control.grid_charge_phases == 1


def test_the_rate_is_the_boxs_own_charge_limit_and_unread_refuses_every_charge() -> None:
    facts = SimpleNamespace(inverter_charge_kw=3.4, capacity_kwh=None, max_charge_kw=None)
    assert fixed_rate_kw(EMALDO_LOCAL_CONTROL, facts) == 3.4
    for unread in (None, 0.0, -1.0, math.nan, True):
        facts = SimpleNamespace(inverter_charge_kw=unread, capacity_kwh=15.0, max_charge_kw=None)
        assert fixed_rate_kw(EMALDO_LOCAL_CONTROL, facts) == math.inf


def test_a_hold_writes_a_one_shot_table_and_the_hand_back_the_boxs_own_daily_table() -> None:
    executor, box = _plant()
    now, results = run(executor, box, T0, 4, "hold")
    assert written(results) == [("override", HOLD)] and executor.state.phase == "active"
    assert box.power_kw() == 0.0
    _now, results = run(executor, box, now, 4, None)
    assert written(results) == [("override", COVER_DAILY)]
    assert box.states["override"] == COVER_DAILY and executor.state.phase == "idle"


def test_a_charge_and_a_sale_each_write_their_table() -> None:
    executor, box = _plant()
    run(executor, box, T0, 4, "grid_charge", 3.0)
    assert box.tables == [CHARGE] and box.power_kw() == 3.0
    executor, box = _plant()
    run(executor, box, T0, 4, "export_discharge", 3.0)
    assert box.tables == [SALE] and box.power_kw() == -3.0


def test_a_discharge_to_the_house_is_the_boxs_own_table_and_writes_nothing() -> None:
    executor, box = _plant()
    _now, results = run(executor, box, T0, 4, "discharge_house")
    assert written(results) == []


@pytest.mark.parametrize("found", [CLEAR, OTHER, CHARGE])
def test_nothing_starts_without_the_persons_daily_cover_table(found: str) -> None:
    executor, box = _plant()
    box.states["override"] = found
    box.states["box_baseline"] = "none"  # an empty table idles on today's firmware
    _now, results = run(executor, box, T0, 4, "hold")
    assert written(results) == [] and box.states["override"] == found
    assert {event["reason"] for event in events(results, "not_started")} == {"emaldo_base_table"}


@pytest.mark.parametrize(
    "guard, reading, why",
    [
        ("box_role", "bridge", "emaldo_not_driver"),
        ("box_role", "offline", "emaldo_not_driver"),
        ("box_role", None, "emaldo_not_driver"),
        ("box_version", "too_old", "emaldo_version_too_old"),
        ("box_writes", "off", "driver_writes_off"),
        ("box_clock", "mismatch", "emaldo_clock_mismatch"),
        ("box_clock", None, "emaldo_clock_mismatch"),
    ],
)
def test_a_guard_that_fails_starts_nothing_and_hands_a_running_action_back(
    guard: str, reading: str | None, why: str
) -> None:
    executor, box = _plant()
    box.states[guard] = reading  # type: ignore[assignment]
    _now, results = run(executor, box, T0, 4, "hold")
    assert written(results) == []
    assert {event["reason"] for event in events(results, "not_started")} == {why}
    executor, box = _plant()
    now, _results = run(executor, box, T0, 4, "hold")
    assert box.states["override"] == HOLD
    box.states[guard] = reading  # type: ignore[assignment]
    _now, results = run(executor, box, now, 4, "hold")
    assert [event["reason"] for event in events(results, "hand_back")] == [why]
    assert box.states["override"] == COVER_DAILY and written(results) == [("override", COVER_DAILY)]


def test_a_table_someone_else_wrote_is_given_up_and_never_written_over() -> None:
    executor, box = _plant()
    now, _results = run(executor, box, T0, 4, "grid_charge", 3.0)
    box.states["override"] = OTHER
    _now, results = run(executor, box, now, 6, "grid_charge", 3.0)
    assert written(results) == [] and box.states["override"] == OTHER
    assert events(results, "external")


def test_a_lease_that_ran_out_is_handed_back_to_the_daily_table() -> None:
    executor, box = _plant()
    now, _results = run(executor, box, T0, 4, "grid_charge", 3.0)
    box.states["override"] = CLEAR  # the box cleared it at its deadline (a renewal that never landed)
    _now, results = run(executor, box, now, 4, "grid_charge", 3.0)
    assert events(results, "lapsed") and ("override", COVER_DAILY) in written(results)


def test_the_box_s_own_policy_mode_stops_control() -> None:
    executor, box = _plant()
    now, _results = run(executor, box, T0, 4, "hold")
    box.mode = "optimize"
    _now, results = run(executor, box, now, 4, "hold")
    assert executor.state.phase != "active" and box.states["override"] == COVER_DAILY


def test_renewals_rewrite_the_table_every_five_minutes() -> None:
    executor, box = _plant()
    run(executor, box, T0, 4 + int(700 / 5), "hold")
    assert box.tables.count(HOLD) >= 3


def test_the_hardware_test_times_the_lease_though_the_rate_is_fixed() -> None:
    expiry = HardwareRun._hardware_test_deadman(SimpleNamespace(), EMALDO_LOCAL_CONTROL)  # type: ignore[arg-type]
    assert expiry is EMALDO_LOCAL_CONTROL.expiry


# --- the mirror over MQTT --------------------------------------------------------------------------------------------

ENTITY = "sensor.emaldo_power_core_optimizer"
DEVICE = "HMvTESTDEVICE1"
BASE = "emaldo/powercore"


class _Message(SimpleNamespace):
    pass


async def _mirror(hass: HomeAssistant, sw_version: str = "0.6.0") -> tuple[emaldo_mqtt.Mirror, dict[str, Any]]:
    entry = MockConfigEntry(domain="mqtt", data={"discovery_prefix": "homeassistant"})
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("mqtt", DEVICE)},
        manufacturer="Emaldo (community Rust driver)", sw_version=sw_version,
    )
    er.async_get(hass).async_get_or_create(
        "sensor", "mqtt", f"emaldo-local:{DEVICE}:optimizer", suggested_object_id="emaldo_power_core_optimizer",
        device_id=device.id, config_entry=entry,
    )
    handlers: dict[str, Any] = {}

    async def subscribe(_hass: Any, topic: str, handler: Any, _qos: int = 0) -> Any:
        handlers[topic] = handler
        return lambda: handlers.pop(topic, None)

    async def ready(_hass: Any) -> bool:
        return True

    with patch("homeassistant.components.mqtt.async_subscribe", subscribe), patch(
        "homeassistant.components.mqtt.async_wait_for_mqtt_client", ready
    ):
        mirror = emaldo_mqtt.mirror(hass)
        assert mirror.read(ENTITY, "override") is None  # starts the subscriptions
        await hass.async_block_till_done()
        handlers[f"homeassistant/select/{DEVICE}/work_mode/config"](
            _Message(payload=json.dumps({"cmd_t": f"{BASE}/cmd/set_mode"}))
        )
        handlers[f"homeassistant/sensor/{DEVICE}/optimizer/config"](
            _Message(payload=json.dumps({"stat_t": f"{BASE}/policy/mode"}))
        )
        await hass.async_block_till_done()
    return mirror, handlers


def _send(handlers: dict[str, Any], topic: str, body: Any) -> None:
    handlers[f"{BASE}/{topic}"](_Message(payload=body if isinstance(body, str) else json.dumps(body)))


async def test_the_topics_come_from_the_boxs_discovery_and_the_guards_read_from_them(hass: HomeAssistant) -> None:
    mirror, handlers = await _mirror(hass)
    assert mirror.boxes[ENTITY].base == BASE
    assert mirror.read(ENTITY, "box_role") == "offline"
    _send(handlers, "status", "online")
    assert mirror.read(ENTITY, "box_role") is None
    _send(handlers, "role", "driver")
    assert mirror.read(ENTITY, "box_role") == "driver"
    _send(handlers, "role", "bridge")
    _send(handlers, "role", "driver")
    assert mirror.read(ENTITY, "box_role") == "bridge", "a bridge on the same prefix is not forgotten"
    assert mirror.read(ENTITY, "box_version") == "ok"
    hass.states.async_set(ENTITY, "auto", {"writes_enabled": False})
    assert mirror.read(ENTITY, "box_writes") == "off"
    hass.states.async_set(ENTITY, "auto", {"writes_enabled": True})
    assert mirror.read(ENTITY, "box_writes") == "on"
    emaldo_table.set_reader(None)


async def test_an_old_driver_is_too_old(hass: HomeAssistant) -> None:
    mirror, _handlers = await _mirror(hass, sw_version="0.5.4")
    assert mirror.read(ENTITY, "box_version") == "too_old"
    emaldo_table.set_reader(None)


async def test_discovery_configs_that_disagree_give_no_topic_and_no_write(hass: HomeAssistant) -> None:
    mirror, handlers = await _mirror(hass)
    handlers[f"homeassistant/sensor/{DEVICE}/optimizer/config"](
        _Message(payload=json.dumps({"stat_t": "elsewhere/policy/mode"}))
    )
    await hass.async_block_till_done()
    assert mirror.boxes[ENTITY].base is None
    assert mirror.read(ENTITY, "override") is None
    with pytest.raises(ValueError, match="command topic"):
        mirror.publish_data(ENTITY, HOLD)
    emaldo_table.set_reader(None)


async def test_a_write_is_taken_only_on_the_boxs_ok_and_the_table_after_it(hass: HomeAssistant) -> None:
    mirror, handlers = await _mirror(hass)
    _send(handlers, "policy/override", {"slots": [COVER] * 96, "repeat": True, "until": 0})
    assert mirror.read(ENTITY, "override") == COVER_DAILY

    call = emaldo_mqtt.publish_call(hass, ENTITY, CHARGE)
    assert call[:2] == ("mqtt", "publish")
    data = call[2]
    assert data["topic"] == f"{BASE}/cmd/set_override" and data["qos"] == 1 and data["retain"] is False
    sent = json.loads(data["payload"])
    assert sent["repeat"] is False and decode(sent, sent["until"] - LEASE_S + 1) == CHARGE

    # The old table, before the box answered: no reading.
    _send(handlers, "policy/override", {"slots": [COVER] * 96, "repeat": True, "until": 0})
    assert mirror.read(ENTITY, "override") is None
    _send(handlers, "resp/set_override", {"ok": False, "error": "slots must be empty, 96, or 192 entries"})
    _send(handlers, "policy/override", sent)
    assert mirror.read(ENTITY, "override") is None, "a refusal is never a write taken"
    _send(handlers, "resp/set_override", {"ok": True, "result": "override set"})
    assert mirror.read(ENTITY, "override") is None, "the table published before the answer does not count"
    _send(handlers, "policy/override", sent)
    assert mirror.read(ENTITY, "override") == CHARGE
    # Another `until` (someone else's one-shot of the same kind): not SpotNav's.
    _send(handlers, "policy/override", {**sent, "until": sent["until"] + 60})
    assert mirror.read(ENTITY, "override") == OTHER
    # A table older than STALE_S is no reading.
    mirror.boxes[ENTITY].table_at -= emaldo_mqtt.STALE_S + 1  # type: ignore[operator]
    assert mirror.read(ENTITY, "override") is None
    emaldo_table.set_reader(None)


async def test_the_clock_guard_reads_the_boxs_reason_against_its_table(hass: HomeAssistant) -> None:
    mirror, handlers = await _mirror(hass)
    _send(handlers, "policy/override", {"slots": [COVER] * 96, "repeat": True})
    now = datetime.now(STOCKHOLM)
    index = slot_index(now.timestamp(), STOCKHOLM)
    with patch("custom_components.spotnav.battery.emaldo_mqtt.dt_util.get_default_time_zone", return_value=STOCKHOLM):
        hass.states.async_set(ENTITY, "auto", {"reason": f"mode=selfuse; slot[{index}]=0x65; soc=50%"})
        assert mirror.read(ENTITY, "box_clock") == "ok"
        hass.states.async_set(ENTITY, "auto", {"reason": f"mode=selfuse; slot[{(index + 8) % 96}]=0x65; soc=50%"})
        assert mirror.read(ENTITY, "box_clock") == "mismatch"
    emaldo_table.set_reader(None)


def test_without_a_mirror_a_mirrored_role_reads_nothing() -> None:
    emaldo_table.set_reader(None)
    assert emaldo_table.mirrored(ENTITY, "override") is None
    emaldo_table.set_reader(lambda _entity, _key: 1 / 0)  # type: ignore[arg-type, return-value]
    assert emaldo_table.mirrored(ENTITY, "override") is None
    emaldo_table.set_reader(None)



def test_the_verification_runs_every_mode_and_leaves_the_box_on_its_daily_table() -> None:
    from tests.test_battery_verify import _outcomes, _verify  # noqa: PLC0415

    executor, box = _plant()
    verification = _verify(executor, box, modes=("hold", "charge", "discharge_house"))
    assert verification.done
    assert _outcomes(verification) == {
        "hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"
    }
    assert box.states["override"] == COVER_DAILY and executor.state.phase == "idle"
    assert box.tables[0] == HOLD and CHARGE in box.tables and box.tables[-1] == COVER_DAILY


def test_the_boxs_charge_and_discharge_power_are_read_as_its_limits_and_set_the_rate() -> None:
    from custom_components.spotnav.battery.facts import EntityFact, battery_facts  # noqa: PLC0415

    def entity(domain: str, key: str, state: str, unit: str | None = None) -> EntityFact:
        return EntityFact(
            entity_id=f"{domain}.pc_{key}", platform="mqtt", unique_id=f"emaldo-local:{DEVICE}:{key}", device_id="pc",
            config_entry_id="mqtt", state=state, unit=unit,
        )

    entities = [
        entity("sensor", "battery_power", "0", "W"), entity("sensor", "battery_soc", "55", "%"),
        entity("sensor", "optimizer", "auto"), entity("number", "charge_limit", "3000", "W"),
        entity("number", "discharge_limit", "2500", "W"),
    ]
    facts = battery_facts(entities[0], entities, manufacturer="Emaldo (community Rust driver)")
    assert (facts.inverter_charge_kw, facts.inverter_discharge_kw) == (3.0, 2.5)
    assert facts.management.state == "free" and fixed_rate_kw(EMALDO_LOCAL_CONTROL, facts) == 3.0


def test_the_hardware_test_s_deadline_has_room_for_the_sale_step_and_the_lease() -> None:
    from custom_components.spotnav.hardware_test import MAX_TEST, HardwareTest  # noqa: PLC0415

    step_s = 300.0 + 1800.0 + 60.0 + 30.0
    control = SimpleNamespace(
        hardware_test_deadman=lambda: True, hardware_test_deadman_s=lambda: step_s,
        recipe=lambda: EMALDO_LOCAL_CONTROL, hardware_test_tou_s=lambda: None,
    )
    test = SimpleNamespace(site=SimpleNamespace(battery_control=control))
    deadline = HardwareTest._max_test(test)  # type: ignore[arg-type]
    assert deadline.total_seconds() == 900.0 + step_s + 120.0 > MAX_TEST.total_seconds() + step_s


def test_a_box_whose_default_covers_the_house_is_taken_from_its_empty_table_and_handed_back_by_a_clear() -> None:
    executor, box = _plant(default_cover=True)
    box.states["override"] = CLEAR
    now, results = run(executor, box, T0, 4, "grid_charge", 3.0)
    assert written(results) == [("override", CHARGE)] and box.power_kw() == 3.0
    _now, results = run(executor, box, now, 4, None)
    assert written(results) == [("override", CLEAR)] and box.states["override"] == CLEAR
    assert executor.state.phase == "idle" and box.power_kw() == -2.0
    # Covering the house is the box's own: nothing is written for it.
    executor, box = _plant(default_cover=True)
    box.states["override"] = CLEAR
    _now, results = run(executor, box, T0, 4, "discharge_house")
    assert written(results) == []


def test_a_lease_that_ran_out_on_a_default_covering_box_is_handed_back_without_a_write() -> None:
    executor, box = _plant(default_cover=True)
    box.states["override"] = CLEAR
    now, _results = run(executor, box, T0, 4, "hold")
    box.states["override"] = CLEAR  # the box cleared its table at the deadline; its default covers the house
    _now, results = run(executor, box, now, 40, "hold")
    # Handed back with nothing to write (the empty table is the box as found), then the hold is started again.
    assert events(results, "lapsed") and events(results, "handed_back")
    assert written(results) == [("override", HOLD)] and executor.state.phase == "active"


def test_the_baseline_is_the_daily_table_or_an_empty_table_with_the_default_at_101() -> None:
    now = _ts("2026-12-04T10:04:00")
    daily = {"slots": [COVER] * 96, "repeat": True}
    empty = {"slots": [], "repeat": False, "until": 0}
    assert emaldo_table.baseline(daily, None, now) and emaldo_table.baseline(daily, NEUTRAL, now)
    assert emaldo_table.baseline(empty, COVER, now)
    assert not emaldo_table.baseline(empty, None, now), "no default published: today's firmware idles"
    assert not emaldo_table.baseline(empty, NEUTRAL, now) and not emaldo_table.baseline(empty, 0, now)
    assert not emaldo_table.baseline(one_shot(HOLD, now, STOCKHOLM), COVER, now)
    expired = one_shot(HOLD, now - LEASE_S - 60, STOCKHOLM)
    assert not emaldo_table.baseline(expired, COVER, now), "only an empty table is the default's"
    for raw, code in ((101, 101), ("101", 101), ("0x65", 101), ("0x80", 128), (128, 128), (True, None), ("x", None),
                      (300, None), (None, None)):
        assert emaldo_table.default_code(raw) == code, raw


def test_every_command_carries_an_id_the_firmware_ignores_today() -> None:
    body = payload(CHARGE, _ts("2026-12-04T10:04:00"), STOCKHOLM, "spotnav-1-1")
    assert body["id"] == "spotnav-1-1" and decode(body, _ts("2026-12-04T10:05:00")) == CHARGE
    assert payload(CLEAR, 0, STOCKHOLM, "x") == {"slots": [], "id": "x"}


async def test_a_reply_echoing_another_id_is_not_taken_and_an_echoing_box_must_echo_spotnavs(hass: HomeAssistant) -> None:
    mirror, handlers = await _mirror(hass)
    _send(handlers, "policy/override", {"slots": [COVER] * 96, "repeat": True})
    sent = json.loads(mirror.publish_data(ENTITY, HOLD)["payload"])
    request_id = sent["id"]
    assert request_id.startswith("spotnav-")
    _send(handlers, "resp/set_override", {"ok": True, "id": "someone-else"})
    _send(handlers, "policy/override", sent)
    assert mirror.read(ENTITY, "override") is None, "another command's answer"
    _send(handlers, "resp/set_override", {"ok": True, "id": request_id})
    _send(handlers, "policy/override", sent)
    assert mirror.read(ENTITY, "override") == HOLD
    # The box echoes ids: the next command's answer without SpotNav's id is not taken.
    renewed = json.loads(mirror.publish_data(ENTITY, HOLD)["payload"])
    assert renewed["id"] != request_id
    _send(handlers, "resp/set_override", {"ok": True})
    _send(handlers, "policy/override", renewed)
    assert mirror.read(ENTITY, "override") is None
    _send(handlers, "resp/set_override", {"ok": True, "id": renewed["id"]})
    _send(handlers, "policy/override", renewed)
    assert mirror.read(ENTITY, "override") == HOLD
    emaldo_table.set_reader(None)


async def test_a_box_that_echoes_no_id_keeps_todays_rule(hass: HomeAssistant) -> None:
    mirror, handlers = await _mirror(hass)
    sent = json.loads(mirror.publish_data(ENTITY, SALE)["payload"])
    _send(handlers, "resp/set_override", {"ok": True, "result": "override set"})
    _send(handlers, "policy/override", sent)
    assert mirror.read(ENTITY, "override") == SALE
    emaldo_table.set_reader(None)


async def test_the_default_topic_makes_an_empty_table_the_baseline_and_its_clear_the_hand_back(
    hass: HomeAssistant,
) -> None:
    mirror, handlers = await _mirror(hass)
    _send(handlers, "policy/override", {"slots": [], "repeat": False, "until": 0})
    assert mirror.read(ENTITY, "box_baseline") == "none", "no default published: an empty table idles"
    _send(handlers, "policy/override_default", "128")
    assert mirror.read(ENTITY, "box_baseline") == "none"
    _send(handlers, "policy/override_default", "101")
    assert mirror.read(ENTITY, "box_baseline") == "ok"
    assert mirror.read(ENTITY, "override") == CLEAR
    # Control ran; the hand-back is a clear, taken while the default still reads 101.
    sent = json.loads(mirror.publish_data(ENTITY, CLEAR)["payload"])
    assert sent["slots"] == [] and "until" not in sent
    _send(handlers, "resp/set_override", {"ok": True})
    _send(handlers, "policy/override_default", "0x80")
    _send(handlers, "policy/override", {"slots": [], "repeat": False, "until": 0})
    assert mirror.read(ENTITY, "override") is None, "the default no longer covers the house"
    _send(handlers, "policy/override_default", 101)
    assert mirror.read(ENTITY, "override") == CLEAR
    # A default not republished for STALE_S is unknown again.
    mirror.boxes[ENTITY].default_at -= emaldo_mqtt.STALE_S + 1  # type: ignore[operator]
    assert mirror.read(ENTITY, "box_baseline") == "none"
    emaldo_table.set_reader(None)


async def test_an_empty_table_shows_no_quarter_and_passes_the_clock_guard(hass: HomeAssistant) -> None:
    mirror, handlers = await _mirror(hass)
    _send(handlers, "policy/override", {"slots": [], "repeat": False, "until": 0})
    hass.states.async_set(ENTITY, "auto", {"reason": "mode=auto; soc=50.0%"})
    assert mirror.read(ENTITY, "box_clock") == "ok"
    emaldo_table.set_reader(None)


@pytest.mark.parametrize("house_kw", [0.6, 0.9, 1.2])
def test_a_sale_table_the_box_ignores_while_it_covers_the_house_never_passes(house_kw: float) -> None:
    """The sale step shows export only where the house takes well under the rate (`verify.SALE_HOUSE_SHARE`): a box
    that goes on covering a 0.6-1.2 kW house under its sale table never passes it."""
    from custom_components.spotnav.battery.gate import mode_verdict  # noqa: PLC0415
    from tests.test_battery_verify import _outcomes, _verify  # noqa: PLC0415

    @dataclass
    class _IgnoresSale(Box):
        def power_kw(self, action: str | None = None, rate_kw: float = 0.0) -> float:
            if self.states["override"] == SALE:
                return -min(self.house_kw, self.discharge_limit_kw)
            return super().power_kw(action, rate_kw)

    executor = Executor(EMALDO_LOCAL_CONTROL)
    box = _IgnoresSale(EMALDO_LOCAL_CONTROL, dict(STATES), idle_kw=-2.0, house_kw=house_kw)
    outcome = _outcomes(_verify(executor, box, modes=("hold", "sale"), looks=900, house_kw=house_kw)).get("sale")
    assert outcome is not None and mode_verdict(outcome) != "pass", outcome
