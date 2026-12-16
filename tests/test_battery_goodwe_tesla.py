"""The GoodWe (HACS fork) and Tesla Powerwall (cloud, slow) recipes: recipe data, the mapping per action, the
hand-back, the slow-recipe rules and the note for core GoodWe. Both recipes are mapped from source only, never run
on a device."""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from custom_components.spotnav.battery.adapters import adapter_for
from custom_components.spotnav.battery.commands import (
    GOODWE_CONTROL,
    SOC_DEPTH,
    SOC_FLOOR,
    TESLA_CONTROL,
    TESLA_WRITES_PER_DAY,
    control_for,
    fixed_rate_kw,
    pct_of_rated,
    service_call,
)
from custom_components.spotnav.battery.executor import (
    REARM_S,
    Executor,
    RoleRead,
)
from custom_components.spotnav.battery.facts import BatteryFacts, Management
from custom_components.spotnav.battery.gate import (
    NOT_APPLICABLE_FIXED_CHARGE,
    hardware_test_passed,
    mode_verdict,
    restricted,
)
from custom_components.spotnav.battery.monitor import Capability
from custom_components.spotnav.battery.verify import (
    SLOW_TEST_SLACK_S,
    TEST_CHARGE_SOC_MAX_PCT,
    Sample,
    Timing,
    Verification,
    quick_for,
    supported_modes,
)
from custom_components.spotnav.battery.ledger import READBACK_DEADLINE_S
from tests.battery_control_fakes import T0, TICK, FakeBattery, events, inputs, written
from tests.battery_control_fakes import run as _run


def run(executor, battery, start, looks, action, rate_kw=0.0, **overrides):  # type: ignore[no-untyped-def]
    """The fakes' looks with the phases the shell gives these recipes (`grid_charge_phases`, both 1)."""
    overrides.setdefault("charge_phases", executor.control.grid_charge_phases)
    return _run(executor, battery, start, looks, action, rate_kw, **overrides)

GOODWE_STATES = {"operation_mode": "general", "eco_power": "0", "eco_soc": "0", "depth_of_discharge": "80"}
TESLA_STATES = {"reserve": "20", "grid_charging": "off"}


@dataclass
class _Fake(FakeBattery):
    capacity_kwh: float | None = None
    rated_kw: float | None = 10.0

    def management(self) -> Management:
        return Management("free", "self_consumption", {})

    def facts(self, power_kw: float) -> BatteryFacts:
        return replace(
            super().facts(power_kw), rated_charge_kw=self.rated_kw, capacity_kwh=self.capacity_kwh,
        )


def _goodwe(**kw) -> tuple[Executor, _Fake]:
    return Executor(GOODWE_CONTROL), _Fake(GOODWE_CONTROL, dict(GOODWE_STATES), soc_pct=42.7, **kw)


def _tesla(**kw) -> tuple[Executor, _Fake]:
    return Executor(TESLA_CONTROL), _Fake(TESLA_CONTROL, dict(TESLA_STATES), soc_pct=42.7, **kw)


# --- recipe data ---------------------------------------------------------------------------------------------------


def test_the_recipes_are_registered_and_their_adapters_found_by_platform() -> None:
    assert control_for("goodwe") is GOODWE_CONTROL and control_for("tesla") is TESLA_CONTROL
    assert adapter_for("goodwe").brand == "goodwe"
    assert adapter_for("tesla_fleet").brand == "tesla" and adapter_for("teslemetry").brand == "tesla"


def test_the_recipe_data_of_each_brand() -> None:
    for control in (GOODWE_CONTROL, TESLA_CONTROL):
        # No dead-man, no setpoints: settings only.
        assert control.watchdog_roles == () and control.local_readback
        assert all(role.write_class == "setting" for role in control.roles)
        assert control.grid_charge_phases == 1
        assert not control.supports("export_discharge")
        assert control.supports("hold") and control.supports("grid_charge") and control.supports("discharge_house")
    assert GOODWE_CONTROL.write_cap("setting") == 96 and not GOODWE_CONTROL.slow and not GOODWE_CONTROL.fixed_charge
    assert GOODWE_CONTROL.hacs_roles == ("eco_power", "eco_soc")
    assert TESLA_CONTROL.slow and TESLA_CONTROL.fixed_charge
    # The grid charge's block is a SoC bound SpotNav sets again each block; the control itself has no expiry.
    block = TESLA_CONTROL.expiry_by_action["grid_charge"]
    assert (block.kind, block.renewer, block.window_s, block.renewed_roles) == ("soc_bound", "spotnav", 1800.0, ("reserve",))
    assert TESLA_CONTROL.expiry.kind == "none" and TESLA_CONTROL.charge_block_s == 1800.0
    assert TESLA_CONTROL.write_cap("setting") == TESLA_WRITES_PER_DAY == 24
    assert TESLA_CONTROL.readback_s and TESLA_CONTROL.readback_s > READBACK_DEADLINE_S
    assert TESLA_CONTROL.rearm_s and TESLA_CONTROL.rearm_s > REARM_S
    # The mode is read, never written; the switch only exists with solar.
    assert "default_real_mode" not in " ".join(r.match.pattern.pattern for r in TESLA_CONTROL.roles)
    assert TESLA_CONTROL.role("grid_charging").optional


def test_the_entity_matchers_know_each_integrations_unique_id_shape() -> None:
    gw = {role.name: role.match for role in GOODWE_CONTROL.roles}
    assert gw["operation_mode"].matches("select", "goodwe-operation_mode-9010KETU000W0000")
    assert gw["eco_power"].matches("number", "goodwe-eco_mode_power-9010KETU000W0000")
    assert gw["depth_of_discharge"].matches("number", "goodwe-battery_discharge_depth-SN1")
    assert not gw["eco_power"].matches("number", "goodwe-eco_mode_power_extra-SN1")
    ts = {role.name: role.match for role in TESLA_CONTROL.roles}
    assert ts["reserve"].matches("number", "1234567-backup_reserve_percent")
    assert ts["grid_charging"].matches("switch", "1234567-components_disallow_charge_from_grid_with_solar_installed")
    assert not ts["reserve"].matches("number", "LRW3E7-backup_reserve_percent_x")


# --- the mapping ---------------------------------------------------------------------------------------------------


def test_goodwe_maps_each_action() -> None:
    hold = GOODWE_CONTROL.wanted("hold", 0.0, soc_pct=42.7)
    assert hold["depth_of_discharge"] == 100.0 - 42.0 and hold["operation_mode"] == "<snapshot>"
    charge = GOODWE_CONTROL.wanted("grid_charge", 3.0, rated_kw=10.0)
    assert charge == {"eco_soc": 100.0, "eco_power": 30.0, "depth_of_discharge": "<snapshot>", "operation_mode": "eco_charge"}
    # Rounded down to a whole percent, at least 1, at most 100.
    assert GOODWE_CONTROL.wanted("grid_charge", 2.99, rated_kw=10.0)["eco_power"] == 29.0
    assert GOODWE_CONTROL.wanted("grid_charge", 0.01, rated_kw=10.0)["eco_power"] == 1.0
    assert GOODWE_CONTROL.wanted("grid_charge", 50.0, rated_kw=10.0)["eco_power"] == 100.0
    house = GOODWE_CONTROL.wanted("discharge_house", 0.0)
    assert house["operation_mode"] == "general" and house["eco_power"] == "<snapshot>"
    assert GOODWE_CONTROL.enter_order[-1] == "operation_mode", "numbers first, the select sends the group last"
    assert GOODWE_CONTROL.restore_order[0] == "operation_mode", "mode first back, so no eco group is live"
    # The depth never passes the number's range (0-99).
    assert GOODWE_CONTROL.wanted("hold", 0.0, soc_pct=0.4)["depth_of_discharge"] == 99.0
    assert GOODWE_CONTROL.wanted("hold", 0.0, soc_pct=100.0)["depth_of_discharge"] == 0.0


def test_tesla_maps_each_action() -> None:
    # Rounded down and kept two points under a SoC the cloud may report a minute late; never under 0.
    assert TESLA_CONTROL.wanted("hold", 0.0, soc_pct=42.7)["reserve"] == 40.0, "never at or above the SoC"
    assert TESLA_CONTROL.wanted("hold", 0.0, soc_pct=1.5)["reserve"] == 0.0
    # Grid charging off while holding.
    assert TESLA_CONTROL.wanted("hold", 0.0, soc_pct=42.7)["grid_charging"] is False
    # A charge's reserve is one block ahead of the level: 30 minutes at 5 kW of 13.5 kWh is 18.5 points, rounded up.
    charge = TESLA_CONTROL.wanted("grid_charge", 5.0, soc_pct=42.7, capacity_kwh=13.5)
    assert charge == {"reserve": 61.0, "grid_charging": True}
    assert TESLA_CONTROL.wanted("grid_charge", 5.0, soc_pct=95.0, capacity_kwh=13.5)["reserve"] == 100.0
    assert TESLA_CONTROL.unresolved(TESLA_CONTROL.wanted("grid_charge", 5.0, soc_pct=42.7)) == "size_unknown"
    assert TESLA_CONTROL.wanted("discharge_house", 0.0) == {"reserve": "<snapshot>", "grid_charging": "<snapshot>"}
    assert TESLA_CONTROL.enter_order == ("grid_charging", "reserve") and TESLA_CONTROL.restore_order[0] == "reserve"
    # No site without solar: the optional switch is left out of every state.
    assert "grid_charging" not in TESLA_CONTROL.wanted("grid_charge", 3.0, absent=frozenset({"grid_charging"}))
    # The inverted switch is written as any switch: on means grid charging allowed. A restore writes the state found.
    assert service_call("switch", "switch.x", True)[1] == "turn_on"
    assert service_call("switch", "switch.x", "on")[1] == "turn_on"
    assert service_call("switch", "switch.x", "off")[1] == "turn_off"


def test_a_value_that_needs_a_reading_is_unresolved_without_it() -> None:
    assert GOODWE_CONTROL.unresolved(GOODWE_CONTROL.wanted("hold", 0.0)) == "soc_unknown"
    assert GOODWE_CONTROL.unresolved(GOODWE_CONTROL.wanted("grid_charge", 3.0)) == "rated_unknown"
    assert TESLA_CONTROL.unresolved(TESLA_CONTROL.wanted("hold", 0.0)) == "soc_unknown"
    assert TESLA_CONTROL.unresolved(TESLA_CONTROL.wanted("hold", 0.0, soc_pct=50.0)) is None
    assert SOC_FLOOR != SOC_DEPTH and pct_of_rated(1.5).startswith("<pct_of_rated:")


# --- the executor: writes and hand-back -------------------------------------------------------------------------


def test_a_goodwe_grid_charge_writes_numbers_then_mode_and_hands_back_in_the_restore_order() -> None:
    executor, battery = _goodwe(idle_kw=0.0)
    now, results = run(executor, battery, T0, 10, "grid_charge", 4.0)
    assert written(results) == [("eco_soc", 100.0), ("eco_power", 40.0), ("operation_mode", "eco_charge")]
    assert battery.states["operation_mode"] == "eco_charge"
    _now, results = run(executor, battery, now, 10, "self_consume")
    assert written(results) == [("operation_mode", "general"), ("eco_power", 0.0), ("eco_soc", 0.0)]
    assert battery.states == GOODWE_STATES | {"eco_power": "0", "eco_soc": "0"}
    assert executor.state.phase == "idle" and not executor.state.holds_snapshot


def test_a_goodwe_hold_sets_the_cut_off_to_the_level_and_hands_the_depth_back() -> None:
    executor, battery = _goodwe()
    now, results = run(executor, battery, T0, 6, "hold")
    assert written(results) == [("depth_of_discharge", 58.0)]
    _now, results = run(executor, battery, now, 8, "self_consume")
    assert written(results) == [("depth_of_discharge", 80.0)]
    assert battery.states["depth_of_discharge"] == "80"


@dataclass
class _GoodweModes(_Fake):
    """GoodWe with the adapter's own mode rule: free only in `general` (`adapters.GOODWE`, as `facts._management`
    reads it)."""

    def management(self) -> Management:
        mode = self.states["operation_mode"]
        state = "free" if mode == "general" else "self_managed"
        return Management(state, "self_consumption" if state == "free" else "operating mode", {"operating mode": mode})


def test_a_goodwe_grid_charge_is_not_taken_for_the_plants_own_management() -> None:
    executor, battery = Executor(GOODWE_CONTROL), _GoodweModes(GOODWE_CONTROL, dict(GOODWE_STATES), soc_pct=42.7)
    _now, results = run(executor, battery, T0, 30, "grid_charge", 4.0)
    assert battery.states["operation_mode"] == "eco_charge"
    assert executor.state.phase == "active" and not events(results, "hand_back")
    # An eco charge found at the start is someone else's: refused.
    executor = Executor(GOODWE_CONTROL)
    battery = _GoodweModes(GOODWE_CONTROL, dict(GOODWE_STATES) | {"operation_mode": "eco_charge"}, soc_pct=42.7)
    _now, results = run(executor, battery, T0, 4, "grid_charge", 4.0)
    assert written(results) == []
    assert events(results, "not_started")[0]["reason"].startswith("self_managed")


def test_a_goodwe_charge_that_takes_more_than_its_share_is_handed_back() -> None:
    # The share is reckoned on the BMS' present limit: a battery whose limit rose takes more than commanded.
    executor, battery = _goodwe()
    now, _ = run(executor, battery, T0, 6, "grid_charge", 4.0, headroom_a=30.0)
    _now, results = run(executor, battery, now, 30, "grid_charge", 4.0, headroom_a=30.0, power_kw=6.0, grid_import_kw=7.0)
    assert [e["reason"] for e in events(results, "hand_back")] == ["not_obeyed:grid_charge:over"]
    assert executor.state.blocked == "not_obeyed:grid_charge:over"
    # The sun stored on top of the charge is not the grid's.
    executor, battery = _goodwe()
    now, _ = run(executor, battery, T0, 6, "grid_charge", 4.0, headroom_a=30.0)
    _now, results = run(executor, battery, now, 30, "grid_charge", 4.0, headroom_a=30.0, power_kw=6.0, grid_import_kw=4.2)
    assert not events(results, "hand_back") and executor.state.phase == "active"


@dataclass
class _GoodweInverter(_Fake):
    """The HACS select as at the pinned commit: it sends the eco group (`sent`) when set to eco_charge, and again when
    an eco number's state changes while it is in eco_charge (`select.py` `update_eco_mode_power/soc`)."""

    def apply(self, op):  # type: ignore[no-untyped-def]
        before = dict(self.states)
        taken = super().apply(op)
        mode = self.states["operation_mode"]
        number_changed = op.role in ("eco_power", "eco_soc") and before.get(op.role) != self.states[op.role]
        if (op.role == "operation_mode" and mode == "eco_charge") or (number_changed and mode == "eco_charge"):
            self.sent = {"power": self.states["eco_power"], "soc": self.states["eco_soc"]}
        return taken


def test_a_lowered_goodwe_rate_reaches_the_inverter_by_the_numbers_write() -> None:
    executor = Executor(GOODWE_CONTROL)
    battery = _GoodweInverter(GOODWE_CONTROL, dict(GOODWE_STATES), soc_pct=42.7, idle_kw=0.0)
    now, _ = run(executor, battery, T0, 8, "grid_charge", 6.0, headroom_a=40.0)
    assert battery.sent == {"power": "60", "soc": "100"}
    # The headroom falls: the rate goes down, only the number is written, and the select sends the group again.
    _now, results = run(executor, battery, now, 6, "grid_charge", 6.0, headroom_a=12.0, power_kw=2.0, grid_import_kw=3.0)
    assert [role for role, _value in written(results)] == ["eco_power"]
    assert battery.sent["power"] == battery.states["eco_power"] != "60"


def test_the_facts_read_the_floor_found_not_the_one_spotnav_set() -> None:
    from custom_components.spotnav.battery.facts import EntityFact, battery_facts

    def fact(entity_id: str, platform: str, unique_id: str, state: str) -> EntityFact:
        return EntityFact(entity_id=entity_id, platform=platform, unique_id=unique_id, state=state, unit="%",
                          device_id="D")

    # SpotNav's hold set the floor to the level now (Tesla's reserve 40 %, GoodWe's depth 58 % = floor 42 %); the
    # facts read the value found (reserve 20 %, depth 80 % = floor 20 %), so the plan still sees usable energy.
    for platform, uid, state, found, held_floor in (
        ("tesla_fleet", "123-backup_reserve_percent", "40", "20", 40.0),
        ("goodwe", "goodwe-battery_discharge_depth-SN1", "58", "80", 42.0),
    ):
        battery = fact("sensor.battery_power", platform, "123-battery_power", "1")
        floor_entity = fact("number.floor", platform, uid, state)
        assert battery_facts(battery, [battery, floor_entity]).reserve_soc_pct == held_floor
        facts = battery_facts(battery, [battery, floor_entity], found_states={"number.floor": found})
        assert facts.reserve_soc_pct == 20.0, platform


def test_the_executor_names_the_states_it_found_while_it_holds_a_snapshot() -> None:
    executor, battery = _tesla(capacity_kwh=13.5, rated_kw=None)
    now, _ = run(executor, battery, T0, 8, "hold")
    assert battery.states["reserve"] == "40"
    assert executor.found_states() == {"number.tesla_reserve": "20", "switch.tesla_grid_charging": "off"}
    now, _ = run(executor, battery, now + timedelta(hours=1), 12, "self_consume")
    # Watched a while after the hand-back (a refused restore shows SpotNav's value again): still the value found.
    assert executor.state.phase == "idle" and executor.found_states() == {"number.tesla_reserve": "20"}
    run(executor, battery, now + timedelta(seconds=TESLA_CONTROL.settle_s), 2, "self_consume")
    assert executor.found_states() == {} and executor.state.settle == {}


def _held_then_handed_back(**kw):  # type: ignore[no-untyped-def]
    executor, battery = _tesla(capacity_kwh=13.5, rated_kw=None, **kw)
    now, _ = run(executor, battery, T0, 8, "hold")
    now, results = run(executor, battery, now + timedelta(hours=1), 12, "self_consume")
    assert written(results) == [("reserve", 20.0)] and executor.state.phase == "idle"
    return executor, battery, now


def test_a_restore_the_cloud_does_not_keep_is_written_again_then_blocks_until_set_back() -> None:
    executor, battery, now = _held_then_handed_back()
    for attempt in (1, 2):
        # The cloud's next poll shows SpotNav's reserve again: the restore did not hold.
        battery.states["reserve"] = "40"
        now, results = run(executor, battery, now + timedelta(minutes=1), 12, "self_consume")
        assert [e["attempt"] for e in events(results, "restore_not_held")] == [attempt]
        assert written(results) == [("reserve", 20.0)]
        assert executor.found_states() == {"number.tesla_reserve": "20"}
    battery.states["reserve"] = "40"
    now, results = run(executor, battery, now + timedelta(minutes=1), 12, "self_consume")
    assert written(results) == [] and executor.state.blocked == "restore_not_held:reserve"
    # Blocked: no new action, and the facts still read the floor found.
    now, results = run(executor, battery, now + timedelta(hours=2), 6, "hold")
    assert written(results) == [] and executor.found_states() == {"number.tesla_reserve": "20"}
    # Set back by hand: the block ends by itself.
    battery.states["reserve"] = "20"
    _now, results = run(executor, battery, now, 2, "self_consume")
    assert executor.state.phase == "idle" and executor.state.settle == {} and events(results, "unblocked")


def test_a_restore_that_holds_or_that_someone_else_changes_is_left_alone() -> None:
    executor, battery, now = _held_then_handed_back()
    _now, results = run(executor, battery, now + timedelta(seconds=TESLA_CONTROL.settle_s), 2, "self_consume")
    assert written(results) == [] and executor.state.settle == {}
    executor, battery, now = _held_then_handed_back()
    battery.states["reserve"] = "35"
    _now, results = run(executor, battery, now + timedelta(minutes=1), 4, "self_consume")
    assert written(results) == [] and executor.state.settle == {} and executor.found_states() == {}


def test_the_watch_after_a_hand_back_survives_a_restart() -> None:
    from custom_components.spotnav.battery.executor import ExecState

    executor, battery, now = _held_then_handed_back()
    restored = Executor(TESLA_CONTROL, state=ExecState.from_dict(executor.state.as_dict()))
    assert restored.state.settle == executor.state.settle and restored.state.settle_until == executor.state.settle_until
    battery.states["reserve"] = "40"
    _now, results = run(restored, battery, now + timedelta(minutes=1), 12, "self_consume")
    assert written(results) == [("reserve", 20.0)]


def test_a_slow_recipe_tries_a_restore_given_up_again_hourly_not_every_quarter() -> None:
    from custom_components.spotnav.battery.executor import BLOCKED_RESTORE_S

    executor, battery = _tesla(capacity_kwh=13.5, rated_kw=None)
    now, _ = run(executor, battery, T0, 8, "hold")
    battery.raises = {"reserve"}
    # Every retry of the restore fails (the cloud refuses it): given up, blocked with the snapshot kept.
    now, _ = run(executor, battery, now, 300, "self_consume")
    assert (executor.state.blocked or "").startswith("restore_failed")
    released = executor.state.released_at
    _now, results = run(executor, battery, released + timedelta(seconds=BLOCKED_RESTORE_S + 5), 2, "self_consume")
    assert written(results) == []
    _now, results = run(executor, battery, released + timedelta(seconds=TESLA_CONTROL.restore_retry_s + 5), 2, "self_consume")
    assert ("reserve", 20.0) in written(results)


def test_goodwe_without_a_battery_rating_does_not_start_a_grid_charge() -> None:
    executor, battery = _goodwe(rated_kw=None)
    _now, results = run(executor, battery, T0, 4, "grid_charge", 3.0)
    assert written(results) == []
    assert events(results, "not_started")[0]["reason"] == "rated_unknown"


def test_core_goodwe_without_the_eco_numbers_says_it_needs_the_hacs_integration() -> None:
    executor, battery = _goodwe(missing={"eco_power", "eco_soc"})
    _now, results = run(executor, battery, T0, 4, "grid_charge", 3.0)
    assert written(results) == []
    assert events(results, "not_started")[0]["reason"] == "needs_hacs_integration"
    # Every action restores the eco values, so a hold is not started either.
    executor, battery = _goodwe(missing={"eco_power", "eco_soc"})
    _now, results = run(executor, battery, T0, 6, "hold")
    assert written(results) == [] and events(results, "not_started")[0]["reason"] == "needs_hacs_integration"


def test_a_tesla_hold_and_grid_charge_and_the_hand_back_order() -> None:
    executor, battery = _tesla(idle_kw=0.0, capacity_kwh=13.5, rated_kw=None)
    now, results = run(executor, battery, T0, 8, "hold")
    assert written(results) == [("reserve", 40.0)]
    now += timedelta(hours=1)
    _now, results = run(executor, battery, now, 12, "self_consume")
    assert written(results) == [("reserve", 20.0)]
    now += timedelta(hours=1)
    now, results = run(executor, battery, now, 10, "grid_charge", 3.0, headroom_a=30.0)
    assert written(results) == [("grid_charging", True), ("reserve", 61.0)]
    _now, results = run(executor, battery, now, 12, "self_consume")
    assert written(results) == [("reserve", 20.0), ("grid_charging", "off")]
    assert battery.states == TESLA_STATES | {"reserve": "20", "grid_charging": "off"}


def test_a_tesla_hold_turns_grid_charging_off_and_hands_it_back_as_found() -> None:
    executor, battery = _tesla(capacity_kwh=13.5, rated_kw=None)
    battery.states["grid_charging"] = "on"
    now, results = run(executor, battery, T0, 8, "hold")
    assert written(results) == [("grid_charging", False), ("reserve", 40.0)]
    now += timedelta(hours=1)
    _now, results = run(executor, battery, now, 12, "self_consume")
    assert written(results) == [("reserve", 20.0), ("grid_charging", "on")]
    assert battery.states == TESLA_STATES | {"grid_charging": "on"}


def test_a_switch_found_on_is_handed_back_on() -> None:
    executor, battery = _tesla(idle_kw=0.0, capacity_kwh=13.5, rated_kw=None)
    battery.states["grid_charging"] = "on"
    now, results = run(executor, battery, T0, 8, "grid_charge", 3.0, headroom_a=30.0)
    assert written(results) == [("reserve", 61.0)]
    # Grid charging was allowed before: only the reserve was written, and nothing turns the switch off.
    _now, results = run(executor, battery, now, 12, "self_consume")
    assert written(results) == [("reserve", 20.0)] and battery.states["grid_charging"] == "on"


def test_a_hold_that_charges_from_the_grid_is_handed_back_on_both_brands() -> None:
    for make in (_tesla, _goodwe):
        executor, battery = make(capacity_kwh=13.5, rated_kw=None)
        now, _ = run(executor, battery, T0, 8, "hold")
        assert executor.state.phase == "active"
        # The battery charges 3.3 kW while the site imports 5 kW: the hold is charging from the grid.
        _now, results = run(executor, battery, now, 12, "hold", power_kw=3.3, grid_import_kw=5.0)
        assert [e["reason"] for e in events(results, "hand_back")] == ["not_obeyed:hold:charging"], make
        assert executor.state.blocked == "not_obeyed:hold:charging"


def test_a_hold_that_stores_the_sun_is_kept() -> None:
    for make in (_tesla, _goodwe):
        executor, battery = make(capacity_kwh=13.5, rated_kw=None)
        now, _ = run(executor, battery, T0, 8, "hold")
        # The battery charges 3.3 kW from the sun while the site exports.
        _now, results = run(executor, battery, now, 12, "hold", power_kw=3.3, grid_import_kw=-1.0)
        assert not events(results, "hand_back") and executor.state.phase == "active"


def test_a_tesla_hold_without_the_grid_charging_switch_starts_only_where_its_charge_would_fit() -> None:
    # Without the switch a reserve above the level charges from the grid at the Powerwall's own rate, whatever the
    # margin: the hold must fit as a grid charge must, with the discharge it stops covering counted too.
    executor, battery = _tesla(missing={"grid_charging"}, capacity_kwh=13.5, rated_kw=None)
    _now, results = run(executor, battery, T0, 4, "hold", headroom_a=20.0, power_kw=0.0)
    assert written(results) == [] and events(results, "not_started")[0]["reason"] == "fuse_headroom"
    executor, battery = _tesla(missing={"grid_charging"}, capacity_kwh=13.5, rated_kw=None)
    _now, results = run(executor, battery, T0, 4, "hold", headroom_a=30.0, power_kw=-2.0)
    assert written(results) == [] and events(results, "not_started")[0]["reason"] == "fuse_headroom"
    executor, battery = _tesla(missing={"grid_charging"}, capacity_kwh=None, rated_kw=None)
    _now, results = run(executor, battery, T0, 4, "hold", headroom_a=60.0, power_kw=0.0)
    assert events(results, "not_started")[0]["reason"] == "size_unknown"
    executor, battery = _tesla(missing={"grid_charging"}, capacity_kwh=13.5, rated_kw=None)
    _now, results = run(executor, battery, T0, 8, "hold", headroom_a=30.0, power_kw=0.0)
    assert written(results) == [("reserve", 40.0)]
    # With the switch, grid charging is turned off and the hold needs no such room.
    executor, battery = _tesla(capacity_kwh=None, rated_kw=None)
    _now, results = run(executor, battery, T0, 8, "hold", headroom_a=20.0)
    assert written(results) == [("reserve", 40.0)]


def test_the_gate_refuses_a_hold_that_may_charge_over_the_cap() -> None:
    slot = ("hold", 0.0, None)
    assert restricted(slot, {"hold"}, 4.0, None, 5.0, hold_charges=True) == (("self_consume", 0.0, None), "hold_cap_fixed")
    assert restricted(slot, {"hold"}, 6.0, None, 5.0, hold_charges=True) == (slot, None)
    assert restricted(slot, {"hold"}, 4.0, None, math.inf, hold_charges=True) == (
        ("self_consume", 0.0, None), "hold_size_unknown"
    )
    # A hold that cannot charge (the switch is there) is not capped.
    assert restricted(slot, {"hold"}, 0.0, None, 5.0) == (slot, None)


def test_a_tesla_grid_charge_runs_in_blocks_so_a_lost_home_assistant_leaves_one_block() -> None:
    executor, battery = _tesla(capacity_kwh=13.5, rated_kw=None)
    now, results = run(executor, battery, T0, 8, "grid_charge", 3.0, headroom_a=30.0, power_kw=2.0)
    assert written(results) == [("grid_charging", True), ("reserve", 61.0)]
    # Within the block nothing is written again, though the level rises.
    battery.soc_pct = 50.4
    now, results = run(executor, battery, now, 6, "grid_charge", 3.0, headroom_a=30.0, power_kw=2.0)
    assert written(results) == []
    # A block later the ceiling is set one block ahead of the level then.
    now = T0 + timedelta(seconds=TESLA_CONTROL.charge_block_s + 1)
    now, results = run(executor, battery, now, 8, "grid_charge", 3.0, headroom_a=30.0, power_kw=2.0)
    assert written(results) == [("reserve", 69.0)] and events(results, "block")
    # The level did not move in the next block: nothing to write.
    now += timedelta(seconds=TESLA_CONTROL.charge_block_s)
    _now, results = run(executor, battery, now, 8, "grid_charge", 3.0, headroom_a=30.0, power_kw=2.0)
    assert written(results) == []


def test_a_tesla_site_without_solar_has_no_grid_charging_switch_and_still_charges_by_the_reserve() -> None:
    executor, battery = _tesla(idle_kw=0.0, missing={"grid_charging"}, capacity_kwh=13.5, rated_kw=None)
    _now, results = run(executor, battery, T0, 8, "grid_charge", 3.0, headroom_a=30.0)
    assert written(results) == [("reserve", 61.0)]
    assert not events(results, "not_started")


# --- the slow recipe's rules ---------------------------------------------------------------------------------------


def test_a_slow_recipe_has_no_peak_cover_and_a_fixed_charge_judged_only_on_charging() -> None:
    executor, battery = _tesla(capacity_kwh=13.5, rated_kw=None)
    now, _ = run(executor, battery, T0, 6, "hold")
    # A peak that would lift a fast hold changes nothing here.
    now, results = run(executor, battery, now, 6, "hold", headroom_a=1.6)
    assert not events(results, "peak_cover") and written(results) == []
    assert TESLA_CONTROL.peak_first.get("hold") is None


def test_the_slow_recipe_changes_its_action_no_sooner_than_its_minimum() -> None:
    executor, battery = _tesla(capacity_kwh=13.5, rated_kw=None)
    now, _ = run(executor, battery, T0, 8, "hold")
    now, results = run(executor, battery, now, 6, "grid_charge", 3.0, headroom_a=30.0)
    assert not events(results, "change"), "held back within min_change_s"
    now += timedelta(seconds=TESLA_CONTROL.min_change_s)
    _now, results = run(executor, battery, now, 4, "grid_charge", 3.0, headroom_a=30.0)
    assert events(results, "change")[0]["reason"] == "grid_charge"


def test_a_slow_recipe_waits_longer_to_rearm_and_its_read_back_longer() -> None:
    executor, battery = _tesla(capacity_kwh=13.5, rated_kw=None)
    now, _ = run(executor, battery, T0, 8, "hold")
    now, _ = run(executor, battery, now, 12, "self_consume")
    assert executor.state.phase == "idle"
    _now, results = run(executor, battery, now + timedelta(seconds=REARM_S + 10), 3, "hold")
    assert written(results) == [], "quiet: still rearming after the fast recipes' wait"
    _now, results = run(executor, battery, now + timedelta(seconds=TESLA_CONTROL.rearm_s + 10), 6, "hold")
    assert written(results) == [("reserve", 40.0)]
    # The ledger waits for the cloud: the claim's deadline is the recipe's.
    executor, battery = _tesla(capacity_kwh=13.5, rated_kw=None)
    run(executor, battery, T0, 1, "hold")
    claim = next(iter(executor.ledger.as_dict()["claims"].values()))
    assert claim["deadline"] == (T0 + timedelta(seconds=TESLA_CONTROL.readback_s)).isoformat()


def test_a_slow_recipe_stops_at_its_own_daily_write_cap() -> None:
    executor, battery = _tesla(capacity_kwh=13.5, rated_kw=None)
    executor.state = replace(executor.state, day=T0.date().isoformat(), writes_today=TESLA_WRITES_PER_DAY)
    _now, results = run(executor, battery, T0, 4, "hold")
    assert written(results) == []
    assert events(results, "not_started")[0]["reason"] == "daily_write_cap"


def test_the_fixed_charge_rate_is_the_plants_own_maximum() -> None:
    facts = BatteryFacts(capacity_kwh=13.5)
    assert fixed_rate_kw(TESLA_CONTROL, facts) == 5.0
    assert fixed_rate_kw(TESLA_CONTROL, BatteryFacts(capacity_kwh=27.0)) == 10.0
    # The size unknown: the number of Powerwalls is unknown, so the rate is unbounded (two would be checked as one).
    assert fixed_rate_kw(TESLA_CONTROL, BatteryFacts()) == math.inf
    assert fixed_rate_kw(TESLA_CONTROL, BatteryFacts(rated_charge_kw=7.0)) == math.inf
    assert fixed_rate_kw(TESLA_CONTROL, BatteryFacts(capacity_kwh=13.5, rated_charge_kw=7.0)) == 7.0
    assert fixed_rate_kw(GOODWE_CONTROL, facts) is None


def test_a_fixed_charge_that_does_not_fit_under_the_fuse_is_refused_not_lowered() -> None:
    slot = ("grid_charge", 3.0, None)
    assert restricted(slot, {"grid_charge"}, 4.0, None, 5.0) == ((("self_consume", 0.0, None)), "grid_charge_cap_fixed")
    assert restricted(slot, {"grid_charge"}, 6.0, None, 5.0) == (slot, None)
    assert restricted(slot, {"grid_charge"}, None, None, 5.0) == (slot, None)
    # The size unknown: never run, whatever the cap.
    assert restricted(slot, {"grid_charge"}, None, None, math.inf) == (("self_consume", 0.0, None), "grid_charge_size_unknown")
    # A settable rate is lowered to the cap, as before.
    assert restricted(slot, {"grid_charge"}, 2.0) == (("grid_charge", 2.0, None), "grid_charge_cap")


def test_the_executor_refuses_a_fixed_charge_over_the_live_headroom() -> None:
    executor, battery = _tesla(idle_kw=0.0, capacity_kwh=13.5, rated_kw=None)
    _now, results = run(executor, battery, T0, 4, "grid_charge", 3.0, headroom_a=4.0)
    assert written(results) == []
    assert events(results, "not_started")[0]["reason"] == "fuse_headroom"
    executor, battery = _tesla(idle_kw=0.0, capacity_kwh=13.5, rated_kw=None)
    _now, results = run(executor, battery, T0, 8, "grid_charge", 3.0, headroom_a=30.0)
    assert executor.state.phase == "active" and executor.state.rate_kw == 5.0


def test_a_fixed_charge_without_the_batterys_size_is_refused() -> None:
    executor, battery = _tesla(capacity_kwh=None, rated_kw=None)
    _now, results = run(executor, battery, T0, 4, "grid_charge", 3.0, headroom_a=60.0)
    assert written(results) == [] and events(results, "not_started")[0]["reason"] == "size_unknown"


def test_the_live_check_counts_a_fixed_charge_on_one_phase() -> None:
    # 5 kW on one phase is 21.7 A: 9.5 A of headroom (7.5 A once the margin is kept) is far too little, though as
    # three-phase power it would be 5.2 kW.
    executor, battery = _tesla(idle_kw=0.0, capacity_kwh=13.5, rated_kw=None)
    _now, results = run(executor, battery, T0, 4, "grid_charge", 3.0, headroom_a=9.5)
    assert written(results) == [] and events(results, "not_started")[0]["reason"] == "fuse_headroom"
    executor, battery = _tesla(idle_kw=0.0, capacity_kwh=13.5, rated_kw=None)
    _now, results = run(executor, battery, T0, 4, "grid_charge", 3.0, headroom_a=23.0)
    assert written(results) == [] and events(results, "not_started")[0]["reason"] == "fuse_headroom"
    executor, battery = _tesla(idle_kw=0.0, capacity_kwh=13.5, rated_kw=None)
    _now, results = run(executor, battery, T0, 8, "grid_charge", 3.0, headroom_a=24.0)
    assert executor.state.phase == "active"


def test_the_reads_of_an_absent_optional_role_are_not_needed() -> None:
    assert RoleRead().found is False and TICK


# --- the hardware test of a slow recipe ----------------------------------------------------------------------------


@dataclass
class _Cloud(_Fake):
    """A Powerwall behind Tesla's cloud: a write shows only `delay_s` later (a restore within half a minute)."""

    delay_s: float = 410.0
    now: datetime = T0
    pending: list[tuple[datetime, dict[str, str]]] = field(default_factory=list)

    def apply(self, op):  # type: ignore[no-untyped-def]
        before = dict(self.states)
        taken = super().apply(op)
        after, self.states = dict(self.states), before
        self.pending.append((self.now + timedelta(seconds=30.0 if op.restore else self.delay_s), after))
        return taken

    def tick(self, now: datetime) -> None:
        self.now = now
        for due, states in list(self.pending):
            if due <= now:
                self.states = states
                self.pending.remove((due, states))


def _hardware_test(
    timing: Timing, *, delay_s: float = 410.0, not_applicable_charge: bool = False
) -> tuple[dict[str, str | None], float]:
    """The hardware test's modes on the cloud fake: the outcomes and the minutes it took."""
    executor = Executor(TESLA_CONTROL)
    battery = _Cloud(TESLA_CONTROL, dict(TESLA_STATES), soc_pct=42.7, rated_kw=5.0, capacity_kwh=13.5, delay_s=delay_s)
    now = T0
    verification = Verification(
        executor, now, firmware="x", timing=timing, stop_on_fail=True, charge_soc_max_pct=TEST_CHARGE_SOC_MAX_PCT,
    )
    capability = Capability(rated_charge_kw=5.0, rated_discharge_kw=5.0)
    failed: tuple[str, ...] = ()
    for _ in range(5000):
        battery.tick(now)
        state = executor.state
        # The battery acts once the cloud has the command.
        if not battery.pending:
            battery.action = state.action if state.phase == "active" else None
        battery.rate_kw = state.rate_kw
        sample = Sample(battery.power_kw(battery.action, battery.rate_kw), 5.0, battery.soc_pct, 2.0)
        if not_applicable_charge and verification.current is not None and verification.current.mode == "charge":
            verification.not_applicable(now, NOT_APPLICABLE_FIXED_CHARGE)
        action, rate = verification.command(now, sample, 10.0)
        result = executor.step(
            inputs(battery, now, action, rate, failed=failed, house_deficit_kw=2.0, headroom_a=40.0, charge_phases=1)
        )
        failed = tuple(op.role for op in result.ops if not battery.apply(op))
        verification.after(now, result, sample, capability)
        now += TICK
        if verification.done and executor.state.phase in ("idle", "blocked") and not result.ops and not battery.pending:
            break
    outcomes = {mode: row["outcome"] for mode, row in verification.report()["modes"].items()}
    return outcomes, (now - T0).total_seconds() / 60.0


def test_a_tesla_hardware_test_waits_for_its_rearm_and_the_cloud_and_passes_within_its_deadline() -> None:
    timing = quick_for(TESLA_CONTROL)
    # The re-arm after a hand-back, then the two roles read back in turn at the cloud's longest wait.
    assert timing.command_timeout_s == 900.0 + 2 * 420.0 + SLOW_TEST_SLACK_S
    for delay_s in (0.0, 300.0, 410.0):
        outcomes, minutes = _hardware_test(timing, delay_s=delay_s)
        assert outcomes == {"hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"}
        assert minutes * 60.0 < TESLA_CONTROL.test_total_s
        assert hardware_test_passed(
            {"modes": {name: {"outcome": outcome} for name, outcome in outcomes.items()}}, supported_modes(TESLA_CONTROL)
        )
    # The quick test's own four minutes per command: a slow cloud's hold is given up on.
    outcomes, _minutes = _hardware_test(Timing.quick(), delay_s=410.0)
    assert outcomes["hold"] == "aborted:command_timeout"


def test_every_other_recipe_keeps_the_quick_tests_timing_and_ten_minutes() -> None:
    from custom_components.spotnav.battery.commands import CONTROLS  # noqa: PLC0415

    for control in CONTROLS:
        if control not in (TESLA_CONTROL, GOODWE_CONTROL):
            assert not control.slow and quick_for(control) == Timing.quick(), control.brand
            # A recipe with its own sale step (Sungrow) runs a fifth step: fifteen minutes, same timing.
            assert control.test_total_s == (900.0 if control.sale_step else None), control.brand
    # GoodWe: the quick test's settle and readings, with a command's wait that covers its re-arm.
    timing = quick_for(GOODWE_CONTROL)
    assert not GOODWE_CONTROL.slow and timing.command_timeout_s >= GOODWE_CONTROL.rearm_s + 4 * READBACK_DEADLINE_S
    assert replace(timing, command_timeout_s=Timing.quick().command_timeout_s) == Timing.quick()


def test_a_fixed_charge_that_does_not_fit_is_not_applicable_and_the_test_still_passes_without_a_charge() -> None:
    outcomes, _minutes = _hardware_test(quick_for(TESLA_CONTROL), not_applicable_charge=True)
    assert outcomes == {
        "hold": "obeyed", "charge": NOT_APPLICABLE_FIXED_CHARGE, "discharge_house": "obeyed", "normal": "restored",
    }
    report = {"modes": {name: {"outcome": outcome} for name, outcome in outcomes.items()}}
    assert hardware_test_passed(report, supported_modes(TESLA_CONTROL))
    # No pass of the charge: control runs no grid charge until the routine's own charge step passed.
    assert mode_verdict(NOT_APPLICABLE_FIXED_CHARGE) == "pending"
    # Any other charge left unrun is no pass.
    for other in ("not_judgeable:grid_charge_cap", "skipped", None):
        assert not hardware_test_passed(
            {"modes": report["modes"] | {"charge": {"outcome": other}}}, supported_modes(TESLA_CONTROL)
        )


def test_the_hardware_tests_deadline_is_the_slow_recipes_own_and_ten_minutes_for_every_other() -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from custom_components.spotnav import hardware_test  # noqa: PLC0415

    def deadline(control):  # type: ignore[no-untyped-def]
        battery = SimpleNamespace(
            recipe=lambda: control, hardware_test_deadman=lambda: None, hardware_test_deadman_s=lambda: None,
        )
        runner = object.__new__(hardware_test.HardwareTest)
        runner.site = SimpleNamespace(battery_control=battery)  # type: ignore[assignment]
        return runner._max_test()

    assert deadline(TESLA_CONTROL) == timedelta(minutes=75)
    assert deadline(GOODWE_CONTROL) == timedelta(minutes=60)
    from custom_components.spotnav.battery.commands import SOLAREDGE_CONTROL  # noqa: PLC0415

    assert deadline(SOLAREDGE_CONTROL) == hardware_test.MAX_TEST == timedelta(minutes=10)


def test_a_charge_step_not_applicable_shows_as_skipped_and_leaves_the_test_passed() -> None:
    from custom_components.spotnav import hardware_test  # noqa: PLC0415

    assert hardware_test.battery_step_status(NOT_APPLICABLE_FIXED_CHARGE, False) == "skipped"
    steps = hardware_test.battery_steps({"modes": {
        "hold": {"outcome": "obeyed"}, "charge": {"outcome": NOT_APPLICABLE_FIXED_CHARGE},
        "discharge_house": {"outcome": "obeyed"}, "normal": {"outcome": "restored"},
    }}, None, False)
    assert hardware_test.result_of(steps) == "passed"


def test_a_restore_that_did_not_hold_is_written_again_near_the_fuse_a_few_times() -> None:
    """Blocked with SpotNav's reserve still standing (the charge may run on): a near fuse writes the floor found
    again, for a slow recipe the fuse's six sends and the retries of that one hand-back, and no more."""
    executor, battery, now = _held_then_handed_back()
    for _ in range(3):
        battery.states["reserve"] = "40"
        now, _results = run(executor, battery, now + timedelta(minutes=1), 12, "self_consume")
    assert executor.state.blocked == "restore_not_held:reserve"
    battery.states["reserve"] = "40"
    now, results = run(executor, battery, now, 6, "self_consume")
    assert written(results) == []
    results = []
    for _ in range(360):
        battery.states["reserve"] = "40"  # the cloud never keeps it
        now, more = run(executor, battery, now, 1, "self_consume", headroom_a=0.5)
        results += more
    assert 1 <= len(written(results)) <= 6 + 5 and set(written(results)) == {("reserve", 20.0)}
    assert written(results[180:]) == [], "nothing more in the second half hour"
    assert executor.state.blocked == "restore_not_held:reserve" and not executor.state.holds_snapshot
    assert executor.found_states() == {"number.tesla_reserve": "20"}
    # Set back by hand: the block ends by itself, as before.
    battery.states["reserve"] = "20"
    _now, results = run(executor, battery, now, 2, "self_consume")
    assert executor.state.phase == "idle" and events(results, "unblocked")


# --- GoodWe: no new action while a hand-back is watched ------------------------------------------------------------


def _goodwe_held_and_handed_back() -> tuple[Executor, _Fake, datetime, str]:
    """A hold whose hand-back Home Assistant echoed: the depth reads 80 again and is watched."""
    executor, battery = _goodwe(capacity_kwh=10.0)
    now, _results = run(executor, battery, T0, 12, "hold")
    own = battery.states["depth_of_discharge"]
    assert executor.state.phase == "active" and own != "80"
    now, results = run(executor, battery, now, 13, "self_consume")
    assert written(results) == [("depth_of_discharge", 80.0)] and executor.state.phase == "idle"
    assert "depth_of_discharge" in executor.state.settle
    return executor, battery, now, own


def test_goodwe_starts_nothing_new_while_its_hand_back_is_watched() -> None:
    assert GOODWE_CONTROL.rearm_s == GOODWE_CONTROL.settle_s == TESLA_CONTROL.rearm_s == 900.0
    executor, battery, now, _own = _goodwe_held_and_handed_back()
    # Two minutes and a little after the hand-back, where any other recipe starts again.
    now, results = run(executor, battery, now + timedelta(seconds=REARM_S), 6, "grid_charge", 2.0)
    assert written(results) == [] and executor.state.phase == "idle" and executor.state.settle
    # Once the watch is over the charge starts.
    _now, results = run(executor, battery, now + timedelta(seconds=GOODWE_CONTROL.settle_s), 12, "grid_charge", 2.0)
    assert executor.state.phase == "active" and ("operation_mode", "eco_charge") in written(results)


def test_a_goodwe_restore_the_inverter_did_not_keep_is_written_again_though_a_charge_is_asked_for() -> None:
    executor, battery, now, own = _goodwe_held_and_handed_back()
    now, results = run(executor, battery, now + timedelta(seconds=REARM_S), 6, "grid_charge", 2.0)
    assert written(results) == []
    battery.states["depth_of_discharge"] = own  # a reload shows what the inverter really holds: SpotNav's depth
    _now, results = run(executor, battery, now, 8, "grid_charge", 2.0)
    assert written(results) == [("depth_of_discharge", 80.0)] and battery.states["depth_of_discharge"] == "80"
    assert [event["attempt"] for event in events(results, "restore_not_held")] == [1]
    assert executor.state.restore_values == {} and not (executor.state.blocked or "").startswith("changed_outside")


@dataclass
class _Reverting(_Fake):
    """GoodWe's entities echo a write at once. With `kept` false the inverter did not keep a hand-back: `undo_s`
    later (a reload) the entity shows SpotNav's value again."""

    kept: bool = True
    undo_s: float = 600.0
    now: datetime = T0
    undo: list[tuple[datetime, str, str]] = field(default_factory=list)

    def apply(self, op):  # type: ignore[no-untyped-def]
        before = self.states.get(op.role)
        taken = super().apply(op)
        if op.restore and not self.kept and before is not None and before != self.states.get(op.role):
            self.undo.append((self.now + timedelta(seconds=self.undo_s), op.role, before))
        return taken

    def tick(self, now: datetime) -> None:
        self.now = now
        for row in list(self.undo):
            if row[0] <= now:
                self.states[row[1]] = row[2]
                self.undo.remove(row)


def _goodwe_hardware_test(kept: bool) -> tuple[dict[str, str | None], float, Executor, _Reverting]:
    """The hardware test's modes on GoodWe's fake: the outcomes, the minutes to the test's end, and the plant 20
    minutes after it."""
    executor = Executor(GOODWE_CONTROL)
    battery = _Reverting(GOODWE_CONTROL, dict(GOODWE_STATES), soc_pct=42.7, rated_kw=5.0, capacity_kwh=13.5, kept=kept)
    now = T0
    verification = Verification(
        executor, now, firmware="x", timing=quick_for(GOODWE_CONTROL), stop_on_fail=True,
        charge_soc_max_pct=TEST_CHARGE_SOC_MAX_PCT,
    )
    capability = Capability(rated_charge_kw=5.0, rated_discharge_kw=5.0)
    failed: tuple[str, ...] = ()
    done_at: datetime | None = None
    for _ in range(8000):
        battery.tick(now)
        state = executor.state
        battery.action = state.action if state.phase == "active" else None
        battery.rate_kw = state.rate_kw
        sample = Sample(battery.power_kw(battery.action, battery.rate_kw), 5.0, battery.soc_pct, 2.0)
        if verification.done:
            done_at = done_at or now
            result = executor.step(inputs(battery, now, None, failed=failed, headroom_a=40.0, charge_phases=1))
        else:
            action, rate = verification.command(now, sample, 10.0)
            result = executor.step(
                inputs(battery, now, action, rate, failed=failed, house_deficit_kw=2.0, headroom_a=40.0, charge_phases=1)
            )
            verification.after(now, result, sample, capability)
        failed = tuple(op.role for op in result.ops if not battery.apply(op))
        now += TICK
        if done_at is not None and now - done_at > timedelta(minutes=20):
            break
    assert done_at is not None
    outcomes = {mode: row["outcome"] for mode, row in verification.report()["modes"].items()}
    return outcomes, (done_at - T0).total_seconds() / 60.0, executor, battery


def test_a_goodwe_hardware_test_waits_for_each_re_arm_and_passes_within_its_deadline() -> None:
    outcomes, minutes, executor, battery = _goodwe_hardware_test(kept=True)
    assert outcomes == {"hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"}
    assert 2 * GOODWE_CONTROL.rearm_s < minutes * 60.0 < GOODWE_CONTROL.test_total_s - 600.0
    assert battery.states == GOODWE_STATES and executor.state.phase == "idle"
    assert hardware_test_passed(
        {"modes": {name: {"outcome": outcome} for name, outcome in outcomes.items()}}, supported_modes(GOODWE_CONTROL)
    )


def test_a_goodwe_hardware_test_whose_hand_backs_the_inverter_did_not_keep_does_not_pass() -> None:
    outcomes, _minutes, executor, battery = _goodwe_hardware_test(kept=False)
    assert not hardware_test_passed(
        {"modes": {name: {"outcome": outcome} for name, outcome in outcomes.items()}}, supported_modes(GOODWE_CONTROL)
    )
    # Never left as a pass with the forced charge still set: blocked until the values read as found again.
    assert (executor.state.blocked or "").startswith("restore_not_held")
