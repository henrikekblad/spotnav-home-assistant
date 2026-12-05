"""An Emaldo Power Core under Local control for Emaldo (driver role 0.5.5 or later): the override table SpotNav writes
(`emaldo_table.py`), its read-back over MQTT (`emaldo_mqtt.py`) and the recipe (`commands.EMALDO_LOCAL_CONTROL`)."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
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
from tests.battery_control_fakes import T0, FakeBattery, events, inputs, run, written

STOCKHOLM = ZoneInfo("Europe/Stockholm")
GUARDS_OK = {
    "box_role": "driver", "box_version": "ok", "box_writes": "on", "box_clock": "ok", "box_baseline": "ok", "box_mode": "ok",
}
STATES = {"override": COVER_DAILY, **GUARDS_OK}


@dataclass
class Box(FakeBattery):
    """A Power Core in `auto` as SpotNav reads it through the mirror: the override role reads the table the box
    published (it takes every table it is sent and answers `ok`), the guards their readings. With its daily cover
    table it covers the house; a hold idles; a charge runs at its own charge limit; an empty
    table idles."""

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
    for value in (HOLD, CHARGE):
        assert set(payload(value, _ts("2026-12-04T10:04:00"), STOCKHOLM)) == {"slots", "repeat", "until"}
    for value in (OTHER, SALE):
        with pytest.raises(ValueError, match="no table"):
            payload(value, 0, STOCKHOLM)


def test_a_published_table_decodes_to_the_value_and_anything_else_is_another_writers() -> None:
    now = _ts("2026-12-04T10:04:00")
    for value, byte in ((HOLD, 0x00), (CHARGE, 100)):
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
    two_apart = [NEUTRAL] * 96
    two_apart[40] = two_apart[50] = 100
    # Two quarters apart is SpotNav's shape on a DST night: with nothing sent to compare to, read as its value.
    assert decode({"slots": two_apart, "repeat": False, "until": future}, now) == CHARGE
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
    assert "export_discharge" not in control.states, "no sale: its rate is the box's own, unbounded by the export cap"
    assert control.wanted("discharge_house", 3.0) == {"override": "<snapshot>"}
    assert control.wanted("self_consume", 3.0) == {"override": "<snapshot>"}
    assert control.command_role == "override" and not control.sale_step and control.deadman_must_pass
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


def test_a_charge_writes_its_table_and_a_sale_is_never_written() -> None:
    executor, box = _plant()
    run(executor, box, T0, 4, "grid_charge", 3.0)
    assert box.tables == [CHARGE] and box.power_kw() == 3.0
    executor, box = _plant()
    _now, results = run(executor, box, T0, 4, "export_discharge", 3.0)
    assert box.tables == [] and written(results) == []
    discharge = [NEUTRAL] * 96
    discharge[40] = 0xFF
    table = {"slots": discharge, "repeat": False, "until": int(_ts("2026-12-04T10:20:00"))}
    assert decode(table, _ts("2026-12-04T10:04:00")) == OTHER, "a discharge table is another writer's"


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
    assert mirror.read(ENTITY, "override") is None, "other only once it is read on a later look"
    later = emaldo_mqtt._clock() + emaldo_mqtt.OTHER_CONFIRM_S
    with patch.object(emaldo_mqtt, "_clock", return_value=later):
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


def test_the_hardware_test_s_deadline_has_room_for_the_steps_and_the_lease() -> None:
    from custom_components.spotnav.hardware_test import MAX_TEST, HardwareTest  # noqa: PLC0415

    step_s = 300.0 + 1800.0 + 60.0 + 30.0
    control = SimpleNamespace(
        hardware_test_deadman=lambda: True, hardware_test_deadman_s=lambda: step_s,
        recipe=lambda: EMALDO_LOCAL_CONTROL, hardware_test_tou_s=lambda: None,
    )
    test = SimpleNamespace(site=SimpleNamespace(battery_control=control))
    deadline = HardwareTest._max_test(test)  # type: ignore[arg-type]
    assert deadline.total_seconds() == MAX_TEST.total_seconds() + step_s + 120.0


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
    sent = json.loads(mirror.publish_data(ENTITY, CHARGE)["payload"])
    _send(handlers, "resp/set_override", {"ok": True, "result": "override set"})
    _send(handlers, "policy/override", sent)
    assert mirror.read(ENTITY, "override") == CHARGE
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


# --- review fixes ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "written_at, marked",
    [
        # Spring: 01:50 CET runs the 01:45 quarter, then 03:00 CEST (02:00-03:00 never comes).
        (datetime(2027, 3, 28, 0, 50, tzinfo=ZoneInfo("UTC")).timestamp(), [7, 12]),
        # Autumn: 02:50 CEST runs the 02:45 quarter, then the second 02:00 (CET).
        (datetime(2026, 10, 25, 0, 50, tzinfo=ZoneInfo("UTC")).timestamp(), [8, 11]),
    ],
)
def test_spotnavs_own_table_on_a_dst_night_reads_as_its_value(written_at: float, marked: list[int]) -> None:
    table = one_shot(HOLD, written_at, STOCKHOLM)
    assert [index for index, byte in enumerate(table["slots"]) if byte != NEUTRAL] == marked
    assert decode(table, written_at + 60) == HOLD


async def test_a_table_is_spotnavs_only_with_the_exact_slots_and_until_it_sent(hass: HomeAssistant) -> None:
    mirror, handlers = await _mirror(hass)
    spring = datetime(2027, 3, 28, 0, 50, tzinfo=ZoneInfo("UTC")).timestamp()
    with patch("custom_components.spotnav.battery.emaldo_mqtt.dt_util.get_default_time_zone", return_value=STOCKHOLM), \
            patch.object(emaldo_mqtt, "_clock", return_value=spring):
        sent = json.loads(mirror.publish_data(ENTITY, HOLD)["payload"])
        _send(handlers, "resp/set_override", {"ok": True})
        _send(handlers, "policy/override", sent)
        assert mirror.read(ENTITY, "override") == HOLD
        moved = list(sent["slots"])
        moved[12], moved[13] = NEUTRAL, 0x00
        _send(handlers, "policy/override", {**sent, "slots": moved})
        mirror.read(ENTITY, "override")
    with patch("custom_components.spotnav.battery.emaldo_mqtt.dt_util.get_default_time_zone", return_value=STOCKHOLM), \
            patch.object(emaldo_mqtt, "_clock", return_value=spring + 10):
        assert mirror.read(ENTITY, "override") == OTHER, "the same until with other slots is not SpotNav's"
    emaldo_table.set_reader(None)


def test_after_a_restart_with_no_memory_one_or_two_marked_slots_of_one_byte_read_as_spotnavs() -> None:
    now = _ts("2026-12-04T10:04:00")
    until = int(now) + 600
    for marked in ([40], [40, 41], [40, 50]):
        slots = [NEUTRAL] * 96
        for index in marked:
            slots[index] = 100
        assert decode({"slots": slots, "repeat": False, "until": until}, now) == CHARGE, marked
    three = [NEUTRAL] * 96
    three[40] = three[41] = three[50] = 100
    assert decode({"slots": three, "repeat": False, "until": until}, now) == OTHER
    mixed = [NEUTRAL] * 96
    mixed[40], mixed[41] = 100, 0x00
    assert decode({"slots": mixed, "repeat": False, "until": until}, now) == OTHER


@dataclass
class MirroredBox(Box):
    """A Power Core whose override role SpotNav reads through the real mirror (`emaldo_mqtt.Mirror`): the box takes
    each publish it receives, answers it and republishes its table every look, unless told otherwise. `lose`: replies
    lost (the box takes the table); `refuse`: answers `ok: false` and keeps its table; `raises`: the publish's service
    call raises (nothing reaches the box); `offline`: the box hears nothing and publishes nothing."""

    clock: list[float] = field(default_factory=lambda: [T0.timestamp()])
    looks: int = 0
    lose: bool = False
    refuse: bool = False
    offline: bool = False
    publish_raises: bool = False
    shown: dict[str, Any] = field(default_factory=lambda: {"slots": [COVER] * 96, "repeat": True, "until": 0})
    mirror: Any = None

    #: The driver's version and the Optimizer's state as the mirror reads them (no Home Assistant here).
    version: str = "0.6.0"
    optimizer: str = "auto"

    def __post_init__(self) -> None:
        state = SimpleNamespace(get=lambda _entity: SimpleNamespace(state=self.optimizer, attributes={}))
        self.mirror = emaldo_mqtt.Mirror(SimpleNamespace(states=state))  # type: ignore[arg-type]
        self.mirror._sw_version = lambda _entity: self.version  # type: ignore[method-assign]
        self.mirror.boxes[ENTITY] = emaldo_mqtt.Box(device_id=DEVICE, base=BASE, role="driver", status="online")
        self.states["override"] = None  # type: ignore[assignment]

    @property
    def record(self) -> emaldo_mqtt.Box:
        return self.mirror.boxes[ENTITY]

    def _at(self) -> Any:
        return patch.object(emaldo_mqtt, "_clock", return_value=self.clock[0])

    def reads(self) -> dict[str, RoleRead]:
        if self.looks:
            self.clock[0] += 10.0
        self.looks += 1
        with self._at():
            if not self.offline:
                self.mirror.on_table(self.record, _Message(payload=json.dumps(self.shown), retain=False))
            self.states["override"] = self.mirror.read(ENTITY, "override")  # type: ignore[assignment]
        return super().reads()

    def _apply(self, op: Any) -> bool:
        self.writes.append(op)
        with self._at(), patch(
            "custom_components.spotnav.battery.emaldo_mqtt.dt_util.get_default_time_zone", return_value=STOCKHOLM
        ):
            data = self.mirror.publish_data(ENTITY, op.value)
            if self.publish_raises:
                self.mirror.publish_failed(ENTITY, data)
                return False
            if self.offline:
                return True
            body = json.loads(data["payload"])
            # 0.9.0 echoes the command's id in its reply.
            echo = {"id": body.pop("id")} if emaldo_table.has_mode(self.version) else {}
            if self.refuse:
                self.mirror.on_resp(self.record, _Message(payload=json.dumps({"ok": False, "error": "busy", **echo})))
                return True
            self.shown = {"repeat": False, "until": 0, **body}
            self.tables.append(str(op.value))
            if not self.lose:
                self.mirror.on_resp(self.record, _Message(payload=json.dumps({"ok": True, **echo})))
            self.mirror.on_table(self.record, _Message(payload=json.dumps(self.shown), retain=False))
        return True

    def power_kw(self, action: str | None = None, rate_kw: float = 0.0) -> float:
        value = decode(self.shown, self.clock[0])
        if value == COVER_DAILY:
            return -min(self.house_kw, self.discharge_limit_kw)
        if value == CHARGE:
            return self.charge_limit_kw or 0.0
        return 0.0


def _mirrored() -> tuple[Executor, MirroredBox]:
    return Executor(EMALDO_LOCAL_CONTROL), MirroredBox(EMALDO_LOCAL_CONTROL, dict(STATES), idle_kw=-2.0)


def _hand_back_then_control(executor: Executor, box: MirroredBox, now: datetime) -> None:
    """The fault cleared: the hand-back completes (the daily table on the box) and a new hold runs, no restart."""
    box.lose = box.refuse = box.offline = box.publish_raises = False
    now, _results = run(executor, box, now, 200, None)
    assert decode(box.shown, box.clock[0]) == COVER_DAILY and not executor.state.holds_snapshot, executor.state
    assert "override" not in executor.state.given_up
    if executor.state.phase == "blocked":
        # A running action whose write failed blocks control, as on every brand, until the battery switch resets it.
        assert (executor.state.blocked or "").startswith("write_not_taken"), executor.state.blocked
        executor.reset()
    _now, results = run(executor, box, now, 12, "hold")
    assert ("override", HOLD) in written(results) and executor.state.phase == "active"
    assert decode(box.shown, box.clock[0]) == HOLD


@pytest.mark.parametrize("fault", ["lose", "refuse", "publish_raises", "offline"])
def test_a_hand_back_that_meets_a_fault_is_retried_and_completes_without_a_restart(fault: str) -> None:
    executor, box = _mirrored()
    now, _results = run(executor, box, T0, 6, "hold")
    assert executor.state.phase == "active" and decode(box.shown, box.clock[0]) == HOLD
    setattr(box, fault, True)
    # The plan hands back while the fault lasts ten minutes.
    now, _results = run(executor, box, now, 60, None)
    assert "override" not in executor.state.given_up, "never given up on the box's daily table"
    _hand_back_then_control(executor, box, now)


@pytest.mark.parametrize("fault", ["lose", "refuse", "publish_raises", "offline"])
def test_a_renewal_that_meets_a_fault_never_gives_the_box_up(fault: str) -> None:
    executor, box = _mirrored()
    now, _results = run(executor, box, T0, 6, "grid_charge", 3.0)
    setattr(box, fault, True)
    now, results = run(executor, box, now, 70, "grid_charge", 3.0)
    assert not events(results, "external") and "override" not in executor.state.given_up
    _hand_back_then_control(executor, box, now)


def test_a_lost_reply_leaves_the_mirror_reading_the_table_after_the_writes_deadline() -> None:
    _executor, box = _mirrored()
    record = box.record
    with box._at(), patch(
        "custom_components.spotnav.battery.emaldo_mqtt.dt_util.get_default_time_zone", return_value=STOCKHOLM
    ):
        box.mirror.publish_data(ENTITY, COVER_DAILY)
        box.mirror.on_table(record, _Message(payload=json.dumps(box.shown), retain=False))
        assert box.mirror.read(ENTITY, "override") is None
    box.clock[0] += emaldo_mqtt.ANSWER_WAIT_S
    with box._at():
        assert box.mirror.read(ENTITY, "override") == COVER_DAILY


def test_a_late_reply_or_a_table_from_before_the_command_is_spotnavs_own_not_another_writers() -> None:
    _executor, box = _mirrored()
    record = box.record
    tz = patch("custom_components.spotnav.battery.emaldo_mqtt.dt_util.get_default_time_zone", return_value=STOCKHOLM)
    with box._at(), tz:
        first = json.loads(box.mirror.publish_data(ENTITY, HOLD)["payload"])
        box.mirror.on_resp(record, _Message(payload=json.dumps({"ok": True})))
        box.mirror.on_table(record, _Message(payload=json.dumps(first), retain=False))
        assert box.mirror.read(ENTITY, "override") == HOLD
    box.clock[0] += 300
    with box._at(), tz:
        box.mirror.publish_data(ENTITY, HOLD)  # the renewal
        # The first command's late reply, then the table from before the renewal: both SpotNav's own.
        box.mirror.on_resp(record, _Message(payload=json.dumps({"ok": True})))
        box.mirror.on_table(record, _Message(payload=json.dumps(first), retain=False))
        assert box.mirror.read(ENTITY, "override") == HOLD
    box.clock[0] += 10
    with box._at():
        assert box.mirror.read(ENTITY, "override") == HOLD


def test_another_writers_table_counts_only_on_a_second_look() -> None:
    _executor, box = _mirrored()
    record = box.record
    with box._at(), patch(
        "custom_components.spotnav.battery.emaldo_mqtt.dt_util.get_default_time_zone", return_value=STOCKHOLM
    ):
        sent = json.loads(box.mirror.publish_data(ENTITY, HOLD)["payload"])
        box.mirror.on_resp(record, _Message(payload=json.dumps({"ok": True})))
        foreign = {**sent, "until": sent["until"] + 120}
        box.mirror.on_table(record, _Message(payload=json.dumps(foreign), retain=False))
        assert box.mirror.read(ENTITY, "override") is None
        box.mirror.on_table(record, _Message(payload=json.dumps(sent), retain=False))
        assert box.mirror.read(ENTITY, "override") == HOLD
    box.clock[0] += 10
    with box._at():
        box.mirror.on_table(record, _Message(payload=json.dumps(foreign), retain=False))
        assert box.mirror.read(ENTITY, "override") is None, "a new sighting starts again"
    box.clock[0] += 10
    with box._at():
        assert box.mirror.read(ENTITY, "override") == OTHER


async def test_a_publish_whose_call_raises_is_not_waited_for(hass: HomeAssistant) -> None:
    from custom_components.spotnav.battery.control.io import _async_call  # noqa: PLC0415
    from custom_components.spotnav.battery.executor import Op  # noqa: PLC0415

    mirror, handlers = await _mirror(hass)
    _send(handlers, "policy/override", {"slots": [COVER] * 96, "repeat": True})
    assert mirror.read(ENTITY, "override") == COVER_DAILY
    # No `mqtt.publish` service: the call raises, and the mirror goes on reading the box as before.
    op = Op("override", "publish", ENTITY, HOLD, device_id="DEVICE")
    assert await _async_call(hass, op, Executor(EMALDO_LOCAL_CONTROL)) == "service_failed"
    assert mirror.boxes[ENTITY].sent_at is None
    assert mirror.read(ENTITY, "override") == COVER_DAILY
    emaldo_table.set_reader(None)


async def test_retained_tables_replies_and_defaults_are_not_the_boxs(hass: HomeAssistant) -> None:
    mirror, handlers = await _mirror(hass)
    for topic, body in (
        ("policy/override", {"slots": [COVER] * 96, "repeat": True}), ("resp/set_override", {"ok": True}),
        ("policy/override_default", "101"),
    ):
        handlers[f"{BASE}/{topic}"](_Message(payload=json.dumps(body), retain=True))
    box = mirror.boxes[ENTITY]
    assert box.table is None and box.resp_ok is None and box.default is None
    emaldo_table.set_reader(None)


async def test_the_clock_guard_lets_the_byte_lag_just_after_the_table_changed(hass: HomeAssistant) -> None:
    mirror, handlers = await _mirror(hass)
    start = _ts("2026-12-04T10:07:00")
    tz = patch("custom_components.spotnav.battery.emaldo_mqtt.dt_util.get_default_time_zone", return_value=STOCKHOLM)
    with tz, patch.object(emaldo_mqtt, "_clock", return_value=start):
        _send(handlers, "policy/override", {"slots": [COVER] * 96, "repeat": True})
    hold = one_shot(HOLD, start + 100, STOCKHOLM)
    with tz, patch.object(emaldo_mqtt, "_clock", return_value=start + 100):
        _send(handlers, "policy/override", hold)
        # The box still applies the old table's byte at its quarter on this tick.
        hass.states.async_set(ENTITY, "auto", {"reason": "mode=selfuse; slot[40]=0x65; soc=50%"})
        assert mirror.read(ENTITY, "box_clock") == "ok"
    with tz, patch.object(emaldo_mqtt, "_clock", return_value=start + 100 + emaldo_mqtt.CLOCK_BYTE_SLACK_S + 1):
        assert mirror.read(ENTITY, "box_clock") == "mismatch"
        hass.states.async_set(ENTITY, "auto", {"reason": "mode=idle; slot[40]=0x00; soc=50%"})
        assert mirror.read(ENTITY, "box_clock") == "ok"
        hass.states.async_set(ENTITY, "auto", {"reason": "mode=idle; slot[44]=0x00; soc=50%"})
        assert mirror.read(ENTITY, "box_clock") == "mismatch", "the quarter itself never lags"
    emaldo_table.set_reader(None)


async def test_a_bridge_seen_once_is_forgotten_after_ten_minutes_of_driver_and_online(hass: HomeAssistant) -> None:
    mirror, handlers = await _mirror(hass)
    start = _ts("2026-12-04T10:00:00")
    with patch.object(emaldo_mqtt, "_clock", return_value=start):
        _send(handlers, "status", "online")
        _send(handlers, "role", "bridge")
        _send(handlers, "role", "driver")
        assert mirror.read(ENTITY, "box_role") == "bridge"
    with patch.object(emaldo_mqtt, "_clock", return_value=start + 300):
        _send(handlers, "status", "offline")
        _send(handlers, "status", "online")
    with patch.object(emaldo_mqtt, "_clock", return_value=start + 300 + emaldo_mqtt.BRIDGE_FORGET_S - 1):
        assert mirror.read(ENTITY, "box_role") == "bridge", "the ten minutes start again after an outage"
    with patch.object(emaldo_mqtt, "_clock", return_value=start + 300 + emaldo_mqtt.BRIDGE_FORGET_S):
        assert mirror.read(ENTITY, "box_role") == "driver"
        _send(handlers, "role", "bridge")
        assert mirror.read(ENTITY, "box_role") == "bridge"
    emaldo_table.set_reader(None)


def test_a_driver_newer_than_the_recipe_names_is_unverified() -> None:
    from custom_components.spotnav.battery.emaldo_table import version_tested  # noqa: PLC0415

    assert version_tested("0.5.5") and version_tested("0.6.0") and version_tested("0.6.9")
    assert version_tested("0.9.0") and version_tested("0.9.3")
    for newer in ("0.7.0", "0.7.0-rc1", "0.8.2", "0.9.0-rc1", "0.10.0", "0.10.0-rc1", "1.0", "1.0.0"):
        assert version_ok(newer) and not version_tested(newer), newer
    assert not version_tested(None) and not version_tested("x")


@pytest.mark.parametrize(
    "sw_version, reading",
    [("0.6.0", "ok"), ("0.7.0", "update"), ("0.8.2", "update"), ("0.9.0", "ok"), ("0.10.0", "untested"),
     ("0.5.4", "too_old")],
)
async def test_the_version_guard_reads_old_known_and_newer_releases(
    hass: HomeAssistant, sw_version: str, reading: str
) -> None:
    mirror, _handlers = await _mirror(hass, sw_version=sw_version)
    assert mirror.read(ENTITY, "box_version") == reading
    emaldo_table.set_reader(None)


def test_an_unverified_driver_starts_nothing_and_hands_a_running_action_back_with_its_own_reason() -> None:
    executor, box = _plant()
    box.states["box_version"] = "untested"
    _now, results = run(executor, box, T0, 4, "hold")
    assert written(results) == []
    assert {event["reason"] for event in events(results, "not_started")} == {"emaldo_version_untested"}
    executor, box = _plant()
    now, _results = run(executor, box, T0, 4, "hold")
    box.states["box_version"] = "untested"
    _now, results = run(executor, box, now, 4, "hold")
    assert [event["reason"] for event in events(results, "hand_back")] == ["emaldo_version_untested"]
    assert box.states["override"] == COVER_DAILY


async def test_the_tail_reads_zero_only_after_the_box_ran_its_neutral_quarter_at_0_w_and_the_battery_is_still(
    hass: HomeAssistant,
) -> None:
    mirror, handlers = await _mirror(hass)
    device_id = er.async_get(hass).async_get(ENTITY).device_id  # type: ignore[union-attr]
    entry = hass.config_entries.async_entries("mqtt")[0]
    er.async_get(hass).async_get_or_create(
        "sensor", "mqtt", f"emaldo-local:{DEVICE}:battery_power", suggested_object_id="emaldo_battery_power",
        device_id=device_id, config_entry=entry,
    )
    written_at = _ts("2026-12-04T10:04:00")
    tz = patch("custom_components.spotnav.battery.emaldo_mqtt.dt_util.get_default_time_zone", return_value=STOCKHOLM)
    with tz, patch.object(emaldo_mqtt, "_clock", return_value=written_at):
        sent = json.loads(mirror.publish_data(ENTITY, HOLD)["payload"])
        _send(handlers, "resp/set_override", {"ok": True})
        _send(handlers, "policy/override", sent)
        hass.states.async_set("sensor.emaldo_battery_power", "0", {"unit_of_measurement": "W"})
        hass.states.async_set(ENTITY, "auto", {"reason": "mode=idle; slot[40]=0x00; soc=50%", "setpoint_w": 0})
        assert mirror.read(ENTITY, "box_tail") == "unseen", "the run, not its tail"
    tail_at = _ts("2026-12-04T10:31:00")  # 10:30 is neutral; until is 10:34
    with tz, patch.object(emaldo_mqtt, "_clock", return_value=tail_at):
        _send(handlers, "policy/override", sent)
        hass.states.async_set(ENTITY, "auto", {"reason": "mode=auto; slot[42]=0x80; soc=50%", "setpoint_w": 300})
        assert mirror.read(ENTITY, "box_tail") == "unseen", "a neutral quarter not at 0 W"
        hass.states.async_set(ENTITY, "auto", {"reason": "mode=auto; slot[42]=0x80; soc=50%", "setpoint_w": 0})
        assert mirror.read(ENTITY, "box_tail") == "zero"
    with tz, patch.object(emaldo_mqtt, "_clock", return_value=sent["until"] + 20):
        _send(handlers, "policy/override", {"slots": [], "repeat": False, "until": 0})
        hass.states.async_set(ENTITY, "auto", {"reason": "mode=auto; soc=50%", "setpoint_w": 0})
        assert mirror.read(ENTITY, "box_tail") == "zero"
        hass.states.async_set("sensor.emaldo_battery_power", "-1.2", {"unit_of_measurement": "kW"})
        assert mirror.read(ENTITY, "box_tail") == "unseen", "the battery not still after the clear"
        _send(handlers, "policy/override_default", "101")
        assert mirror.read(ENTITY, "box_tail") == "covers"
    emaldo_table.set_reader(None)


@dataclass
class LeaseBox(Box):
    """A box whose lease ends by itself: `LEASE_S` after SpotNav's last table the override reads `clear`; its tail
    reads `tail` (what the mirror saw of the neutral quarters at 0 W)."""

    now: datetime = T0
    last_write: datetime | None = None
    tail: str = "zero"

    def _apply(self, op: Any) -> bool:
        if op.role == "override" and op.value in (HOLD, CHARGE):
            self.last_write = self.now
            self.states["box_tail"] = "unseen"
        return super()._apply(op)

    def at(self, now: datetime) -> None:
        self.now = now
        if self.last_write is not None and (now - self.last_write).total_seconds() >= LEASE_S:
            if self.states["override"] in (HOLD, CHARGE):
                self.states["override"] = CLEAR
                self.states["box_tail"] = self.tail


@pytest.mark.parametrize("tail, outcome", [("zero", "obeyed"), ("unseen", "partial:fallback_unconfirmed")])
def test_the_hardware_tests_lease_step_requires_the_tail_at_0_w(tail: str, outcome: str) -> None:
    from custom_components.spotnav.battery import gate  # noqa: PLC0415
    from custom_components.spotnav.battery.monitor import Capability  # noqa: PLC0415
    from custom_components.spotnav.battery.verify import Sample, Timing, Verification  # noqa: PLC0415

    executor = Executor(EMALDO_LOCAL_CONTROL)
    box = LeaseBox(EMALDO_LOCAL_CONTROL, dict(STATES), idle_kw=-2.0, tail=tail)
    box.states["box_tail"] = "unseen"
    verification = Verification(
        executor, T0, firmware="0.6.0", modes=("hold", gate.MODE_EXPIRY), timing=Timing.quick(), stop_on_fail=True,
        expiry=EMALDO_LOCAL_CONTROL.expiry, expiry_first=True,
    )
    capability = Capability(rated_charge_kw=3.0, rated_discharge_kw=3.0)
    now = T0
    for _ in range(600):
        box.at(now)
        power = box.power_kw()
        sample = Sample(power, 5.0, 50.0, 2.0, grid_kw=2.0 + power, headroom_a=20.0,
                        reads=dict(box.states))  # type: ignore[arg-type]
        action, rate = verification.command(now, sample, 3.0)
        result = executor.step(inputs(
            box, now, action, rate, power_kw=power, house_deficit_kw=2.0, headroom_a=20.0,
            grid_import_kw=max(2.0 + power, 0.0), expiry_probe=verification.expiry_probe(),
        ))
        for op in result.ops:
            box.apply(op)
        verification.after(now, result, sample, capability)
        now += timedelta(seconds=10)
        if verification.done and executor.state.phase in ("idle", "blocked") and not result.ops:
            break
    row = verification.report()["modes"]["expiry"]
    assert row["outcome"] == outcome, row
    assert box.states["override"] == COVER_DAILY


async def test_a_reload_of_the_mqtt_entry_subscribes_again_and_keeps_what_was_sent(hass: HomeAssistant) -> None:
    from homeassistant.config_entries import ConfigEntryState  # noqa: PLC0415

    mirror, handlers = await _mirror(hass)
    entry = hass.config_entries.async_entries("mqtt")[0]
    sent = json.loads(mirror.publish_data(ENTITY, HOLD)["payload"])
    topics = set(handlers)
    assert f"{BASE}/policy/override" in topics

    async def subscribe(_hass: Any, topic: str, handler: Any, _qos: int = 0) -> Any:
        handlers[topic] = handler
        return lambda: handlers.pop(topic, None)

    with patch("homeassistant.components.mqtt.async_subscribe", subscribe):
        entry.mock_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS)
        assert not set(handlers) & topics, "the mirror's subscriptions end with the MQTT client"
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        await hass.async_block_till_done()
    assert set(handlers) == topics
    _send(handlers, "resp/set_override", {"ok": True})
    _send(handlers, "policy/override", sent)
    assert mirror.read(ENTITY, "override") == HOLD, "SpotNav's table is still known as its own"
    emaldo_table.set_reader(None)


async def test_releasing_the_mirror_ends_its_subscriptions_and_its_watch(hass: HomeAssistant) -> None:
    from homeassistant.config_entries import ConfigEntryState  # noqa: PLC0415

    mirror, handlers = await _mirror(hass)
    entry = hass.config_entries.async_entries("mqtt")[0]
    assert handlers
    emaldo_mqtt.release(hass)
    assert not handlers and not mirror.boxes and emaldo_table.mirrored(ENTITY, "override") is None
    assert emaldo_mqtt._DATA not in hass.data
    entry.mock_state(hass, ConfigEntryState.LOADED)
    await hass.async_block_till_done()
    assert not handlers, "a released mirror never subscribes again by itself"


async def test_the_last_sites_unload_releases_the_mirror(hass: HomeAssistant) -> None:
    from tests.world import setup_charger_and_site  # noqa: PLC0415

    _charger, site = await setup_charger_and_site(hass)
    assert site is not None
    released: list[HomeAssistant] = []
    with patch("custom_components.spotnav.release_emaldo_mirror", released.append):
        assert await hass.config_entries.async_unload(site.entry_id)
    assert released == [hass]


# --- firmware 0.9.0: its own planners, its retained mode, the id in every reply ----------------------------------------


@pytest.mark.parametrize(
    "sw_version, reading",
    [
        ("0.5.4", "too_old"), (None, "too_old"), ("x", "too_old"),
        ("0.5.5", "ok"), ("0.6.0", "ok"), ("0.6.9", "ok"),
        # Planners under one `optimize`, no retained mode, the expiry's setpoint left standing: update.
        ("0.7.0", "update"), ("0.7.2", "update"), ("0.8.2", "update"), ("0.9.0-rc1", "update"),
        ("0.9.0", "ok"), ("v0.9.1", "ok"),
        ("0.10.0-rc1", "untested"), ("0.10.0", "untested"), ("1.0.0", "untested"),
    ],
)
def test_the_version_reading_allows_0_5_5_to_0_6_and_0_9_and_tells_0_7_and_0_8_to_update(
    sw_version: str | None, reading: str
) -> None:
    assert emaldo_table.version_reading(sw_version) == reading


def test_only_0_9_0_and_later_have_the_retained_mode_and_the_echoed_id() -> None:
    assert emaldo_table.has_mode("0.9.0") and emaldo_table.has_mode("0.10.1")
    for older in ("0.8.2", "0.9.0-rc1", "0.6.0", None, ""):
        assert not emaldo_table.has_mode(older), older


def test_a_driver_to_update_starts_nothing_and_says_so_in_the_cards_need() -> None:
    executor, box = _plant()
    box.states["box_version"] = "update"
    _now, results = run(executor, box, T0, 4, "hold")
    assert written(results) == []
    reason = "emaldo_firmware_update:0.9.0"
    assert {event["reason"] for event in events(results, "not_started")} == {reason}
    # Told in the status, as the card's existing "waits for ... 0.9.0 or newer" line.
    assert reason in executor.told_problems(box.reads())
    executor, box = _plant()
    now, _results = run(executor, box, T0, 4, "hold")
    box.states["box_version"] = "update"
    _now, results = run(executor, box, now, 4, "hold")
    assert [event["reason"] for event in events(results, "hand_back")] == [reason]
    assert box.states["override"] == COVER_DAILY


def test_without_the_boxs_mode_on_0_9_nothing_starts_and_a_running_action_is_handed_back() -> None:
    executor, box = _plant()
    box.states["box_mode"] = None  # type: ignore[assignment]
    _now, results = run(executor, box, T0, 4, "hold")
    assert written(results) == []
    assert {event["reason"] for event in events(results, "not_started")} == {"emaldo_mode_unread"}
    executor, box = _plant()
    now, _results = run(executor, box, T0, 4, "hold")
    box.states["box_mode"] = None  # type: ignore[assignment]
    _now, results = run(executor, box, now, 4, "hold")
    assert [event["reason"] for event in events(results, "hand_back")] == ["emaldo_mode_unread"]


def _planner_box(mode: str = "optimal") -> tuple[Executor, Box]:
    """A 0.9.0 box in its own planner with its empty table (the planner runs every quarter)."""
    return _plant(mode=mode)[0], replace(_plant(mode=mode)[1], states={**STATES, "override": CLEAR})


@pytest.mark.parametrize("mode", ["quick", "optimal"])
def test_the_boxs_own_planner_is_only_watched_until_the_person_acknowledges_the_takeover(mode: str) -> None:
    executor, box = _planner_box(mode)
    _now, results = run(executor, box, T0, 4, "hold")
    assert written(results) == []
    assert {event["reason"] for event in events(results, "not_started")} == {f"self_managed:driver policy:{mode}"}
    executor, box = _planner_box(mode)
    now, results = run(executor, box, T0, 4, "hold", takeover=True)
    assert written(results) == [("override", HOLD)] and executor.state.phase == "active"
    # The mode is never written; SpotNav's blocks end in the box's empty table: its planner again.
    _now, results = run(executor, box, now, 6, "self_consume", takeover=True)
    assert written(results) == [("override", CLEAR)] and executor.state.phase == "idle"
    assert box.mode == mode and not executor.state.holds_snapshot


def test_a_taken_over_planner_runs_a_grid_charge_and_writes_nothing_for_the_house() -> None:
    executor, box = _planner_box()
    now, results = run(executor, box, T0, 4, "grid_charge", 3.0, takeover=True)
    assert written(results) == [("override", CHARGE)]
    _now, results = run(executor, box, now, 4, "discharge_house", takeover=True)
    # The quarters SpotNav leaves are the planner's (101 is the planner's quarter in `optimize`): the found empty table.
    assert ("override", CLEAR) in written(results) and box.states["override"] == CLEAR


def test_withdrawing_the_acknowledgement_hands_the_planner_back() -> None:
    executor, box = _planner_box()
    now, _results = run(executor, box, T0, 4, "hold", takeover=True)
    _now, results = run(executor, box, now, 4, "hold", takeover=False)
    assert ("override", CLEAR) in written(results) and executor.state.phase != "active"


@pytest.mark.parametrize("mode", ["idle", "charge", "discharge", "optimize"])
def test_a_manual_mode_or_the_old_optimize_is_never_taken_even_with_the_acknowledgement(mode: str) -> None:
    executor, box = _plant(mode=mode)
    _now, results = run(executor, box, T0, 4, "hold", takeover=True)
    assert written(results) == []


def test_a_manual_mode_is_someone_elses_command_and_the_planners_are_the_boxs_own() -> None:
    assert EMALDO_LOCAL_CONTROL.foreign_states == {"driver policy": frozenset({"idle", "charge", "discharge"})}
    assert EMALDO_LOCAL_CONTROL.takeover == {"driver policy": frozenset({"quick", "optimal"})}
    assert EMALDO_LOCAL_CONTROL.takeover_keeps_mode and EMALDO_LOCAL_CONTROL.recipe_rev == 6
    assert ("box_tail", frozenset({"zero", "covers", "planner"})) in EMALDO_LOCAL_CONTROL.expiry.fallback_confirm


def test_the_planners_override_text_reads_as_the_slot_byte() -> None:
    from custom_components.spotnav.battery.emaldo_table import override_byte  # noqa: PLC0415

    assert override_byte("schedule override: idle") == 0x00
    assert override_byte("schedule override: charge to 100% (soc 40%)") == 100
    assert override_byte("schedule override: charge target 100% reached (soc 100%)") == 100
    assert override_byte("schedule override: discharge to 1% (soc 40%)") == 0xFF
    assert override_byte("absolute-min defence: soc=9.0% <= 10%, hold +60W (was: schedule override: idle)") == 0x00
    for planner in ("Cost optimizer: resting", "mode=optimize; soc=24.0%", None, 3):
        assert override_byte(planner) is None


def test_a_planner_boxs_clock_is_judged_by_the_override_it_shows_at_has_quarter() -> None:
    written_at = _ts("2026-12-04T10:04:00")
    table = one_shot(HOLD, written_at, STOCKHOLM)  # 10:00 and 10:15 idle, until 10:34
    now = written_at + 120
    idle, planner = "schedule override: idle", "Cost optimizer: charging at 2 kW"
    assert clock_agrees(idle, table, now, STOCKHOLM, planner=True)
    assert not clock_agrees(planner, table, now, STOCKHOLM, planner=True), "SpotNav's quarter shows the planner's"
    assert not clock_agrees("schedule override: charge to 100%", table, now, STOCKHOLM, planner=True)
    assert clock_agrees("schedule override: charge to 100%", table, now, STOCKHOLM, planner=True, any_byte=True)
    tail = _ts("2026-12-04T10:31:00")
    assert clock_agrees(planner, table, tail, STOCKHOLM, planner=True), "the tail is the planner's"
    assert not clock_agrees(idle, table, tail, STOCKHOLM, planner=True), "an override where the table has none"
    # Within a minute of the boundary the quarter after counts too (the box's tick, not its clock).
    assert clock_agrees(idle, table, _ts("2026-12-04T10:29:30"), STOCKHOLM, planner=True)
    assert clock_agrees(planner, table, _ts("2026-12-04T10:29:30"), STOCKHOLM, planner=True)
    # Past its deadline the box applies none of it.
    assert clock_agrees(planner, table, table["until"] + 1, STOCKHOLM, planner=True)
    assert clock_agrees(planner, {"slots": []}, now, STOCKHOLM, planner=True)
    daily = {"slots": [COVER] * 96, "repeat": True}
    assert clock_agrees(planner, daily, now, STOCKHOLM, planner=True), "101 is the planner's quarter"


def test_a_planner_box_with_an_empty_table_is_a_baseline_only_in_its_planner() -> None:
    from custom_components.spotnav.battery.emaldo_table import baseline  # noqa: PLC0415

    now = _ts("2026-12-04T10:04:00")
    assert baseline({"slots": []}, None, now, planner=True)
    assert not baseline({"slots": []}, None, now)
    assert baseline({"slots": [COVER] * 96, "repeat": True}, None, now, planner=True)
    assert not baseline(one_shot(HOLD, now, STOCKHOLM), None, now, planner=True), "a schedule is never a baseline"


async def test_on_0_9_the_mode_must_have_been_received_before_0_9_the_optimizer_alone_says_it(
    hass: HomeAssistant,
) -> None:
    mirror, handlers = await _mirror(hass, sw_version="0.6.0")
    assert mirror.read(ENTITY, "box_mode") == "ok", "before 0.9.0 the Optimizer's state alone"
    emaldo_table.set_reader(None)
    hass.data.pop("spotnav_emaldo_mqtt", None)
    mirror, handlers = await _mirror(hass, sw_version="0.9.0")
    assert f"{BASE}/policy/mode" in handlers
    assert mirror.read(ENTITY, "box_mode") is None, "no retained mode yet: nothing is written"
    handlers[f"{BASE}/policy/mode"](_Message(payload=b"optimal", retain=True))
    assert mirror.read(ENTITY, "box_mode") == "ok", "the retained mode is the box's, taken"
    _send(handlers, "policy/mode", "optimize")
    assert mirror.read(ENTITY, "box_mode") is None, "a word 0.9.0 does not publish"
    emaldo_table.set_reader(None)


async def test_a_planner_box_on_0_9_reads_its_empty_table_as_its_baseline_its_tail_and_takes_the_clear(
    hass: HomeAssistant,
) -> None:
    mirror, handlers = await _mirror(hass, sw_version="0.9.0")
    _send(handlers, "policy/override", {"slots": [], "repeat": False, "until": 0})
    hass.states.async_set(ENTITY, "optimal", {"reason": "Cost optimizer: resting"})
    assert mirror.read(ENTITY, "box_baseline") == "ok"
    assert mirror.read(ENTITY, "box_tail") == "planner"
    assert mirror.read(ENTITY, "box_clock") == "ok"
    data = mirror.publish_data(ENTITY, CLEAR)
    _send(handlers, "resp/set_override", {"ok": True, "id": json.loads(data["payload"])["id"]})
    _send(handlers, "policy/override", {"slots": [], "repeat": False, "until": 0})
    assert mirror.read(ENTITY, "override") == CLEAR, "the hand-back clear gives the box back to its planner"
    # In `auto` with the default idle the same empty table covers nothing: no baseline, the clear not taken.
    hass.states.async_set(ENTITY, "auto", {"reason": "mode=auto; soc=50%"})
    assert mirror.read(ENTITY, "box_baseline") == "none"
    assert mirror.read(ENTITY, "override") is None
    # A 0.6 box's `optimize` is no planner SpotNav takes over.
    emaldo_table.set_reader(None)
    hass.data.pop("spotnav_emaldo_mqtt", None)
    mirror, handlers = await _mirror(hass, sw_version="0.6.0")
    _send(handlers, "policy/override", {"slots": [], "repeat": False, "until": 0})
    hass.states.async_set(ENTITY, "optimal", {"reason": "x"})
    assert mirror.read(ENTITY, "box_baseline") == "none"
    emaldo_table.set_reader(None)


async def test_on_0_9_a_reply_counts_only_with_spotnavs_own_id_from_the_first_publish(hass: HomeAssistant) -> None:
    mirror, handlers = await _mirror(hass, sw_version="0.9.0")
    hass.states.async_set(ENTITY, "auto", {})
    data = mirror.publish_data(ENTITY, HOLD)
    sent = json.loads(data["payload"])
    _send(handlers, "resp/set_override", {"ok": True})
    _send(handlers, "policy/override", {key: value for key, value in sent.items() if key != "id"})
    assert mirror.read(ENTITY, "override") is None, "a reply without the id is not SpotNav's on 0.9.0"
    _send(handlers, "resp/set_override", {"ok": True, "id": sent["id"]})
    _send(handlers, "policy/override", {key: value for key, value in sent.items() if key != "id"})
    assert mirror.read(ENTITY, "override") == HOLD
    emaldo_table.set_reader(None)


def test_a_box_switched_from_its_planner_to_auto_while_spotnav_ran_is_handed_back_by_the_clear_without_retries() -> None:
    executor = Executor(EMALDO_LOCAL_CONTROL)
    box = MirroredBox(
        EMALDO_LOCAL_CONTROL, dict(STATES), idle_kw=-2.0, mode="optimal", version="0.9.0", optimizer="optimal",
        shown={"slots": [], "repeat": False, "until": 0},
    )
    now, results = run(executor, box, T0, 6, "hold", takeover=True)
    assert ("override", HOLD) in written(results) and executor.state.phase == "active"
    # The person sets the box to auto: free now, SpotNav runs on; its hand-back is the empty table found.
    box.optimizer = box.mode = "auto"
    now, _results = run(executor, box, now, 6, "hold", takeover=True)
    _now, results = run(executor, box, now, 12, "self_consume", takeover=True)
    assert written(results).count(("override", CLEAR)) == 1, "taken at once, no retry"
    assert box.shown["slots"] == [] and executor.state.phase == "idle" and not executor.state.holds_snapshot
    assert "override" not in executor.state.given_up and not events(results, "restore_failed")


async def test_the_clear_after_a_planner_take_is_taken_in_auto_but_not_after_a_take_in_auto(hass: HomeAssistant) -> None:
    mirror, handlers = await _mirror(hass, sw_version="0.9.0")
    empty = {"slots": [], "repeat": False, "until": 0}

    def send(value: str) -> None:
        sent = json.loads(mirror.publish_data(ENTITY, value)["payload"])
        _send(handlers, "resp/set_override", {"ok": True, "id": sent.pop("id")})
        _send(handlers, "policy/override", empty if value == CLEAR else {"repeat": False, **sent})

    hass.states.async_set(ENTITY, "optimal", {})
    send(HOLD)
    hass.states.async_set(ENTITY, "auto", {})
    send(HOLD)  # a renewal in auto keeps the take from the planner
    send(CLEAR)
    assert mirror.read(ENTITY, "override") == CLEAR
    assert mirror.read(ENTITY, "override") == CLEAR, "read again on the next look"
    # A new take in auto (default idle): its clear is not the box as found.
    send(HOLD)
    send(CLEAR)
    assert mirror.read(ENTITY, "override") is None
    emaldo_table.set_reader(None)
