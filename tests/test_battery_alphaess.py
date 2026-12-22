"""Alpha ESS SMILE through `alphaess_modbus` (senalse `b256f55`, v1.15.0, for the reads; `769257a`, v1.17.1, for the
control): found by the key at the end of the unique id (`<config entry id>_<key>`). The cloud integration `alphaess` names
its entities by English display names and is not read.

The registry is the fixture `alphaess` in `tests/fixtures/battery/brands.json`. The control recipe
(`commands.ALPHAESS_CONTROL`) runs through the executor against a fake inverter that does what the integration's source
says: the numbers are its own values, sent only in the dispatch block; the Dispatch switch writes the whole block and
arms the integration's timer; a change while a dispatch runs sends the block again; the inverter ends a dispatch by
itself when the block's duration runs out. Nothing here has run on a plant.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from custom_components.spotnav.battery import commands, gate, optin
from custom_components.spotnav.battery.adapters import ALPHAESS, adapter_for
from custom_components.spotnav.battery.coexist import coexistence_for, outside_integrations
from custom_components.spotnav.battery.commands import (
    ALPHAESS_CONTROL,
    ALPHAESS_LEASE_S,
    CONTROLS,
    NORMAL,
    control_for,
    field_tested,
    hardware_test_first,
    service_call,
)
from custom_components.spotnav.battery.control import BatteryControl
from custom_components.spotnav.battery.executor import (
    REARM_S,
    ExecState,
    Executor,
    Ledger,
    Monitor,
    RoleRead,
    StepResult,
    preview,
)
from custom_components.spotnav.battery.executor.reads import role_reads
from custom_components.spotnav.battery.facts import EntityFact, Management, battery_facts
from tests.battery_control_fakes import T0, TICK, FakeBattery, events, inputs, written

from tests.test_battery_facts import BRANDS, _entities, _facts
from tests.test_site_detection import Registry


def test_only_the_modbus_integration_has_an_adapter_and_the_recipe_writes_through_it() -> None:
    assert adapter_for("alphaess_modbus", "AlphaESS") is ALPHAESS
    assert adapter_for("alphaess", "AlphaESS") is None
    control = commands.control_for("alphaess")
    assert control is commands.ALPHAESS_CONTROL and control.adapter is ALPHAESS
    # The adapter itself reads only; the recipe writes the integration's dispatch entities.
    assert ALPHAESS.hold is None and ALPHAESS.grid_charge is None


def test_it_reads_level_counters_firmware_and_the_floor() -> None:
    facts = _facts("alphaess")

    assert facts.brand == "alphaess"
    assert facts.soc_pct == 64.0
    assert (facts.charged_total_kwh, facts.discharged_total_kwh) == (4100.5, 3800.2)
    # The EMS version, not the inverter's DSP version.
    assert facts.firmware == "V0.11.627"
    assert facts.reserve_soc_pct == 10.0
    # The BMS's present current limit is no rating, and no size is read while its sensor is disabled.
    assert facts.rated_charge_kw is None and facts.rated_discharge_kw is None
    assert facts.capacity_kwh is None


def test_the_grid_charged_counter_is_not_the_charge_counter() -> None:
    facts = _facts("alphaess")

    assert facts.sources["charged_total"] == "sensor.alphaess_total_energy_charge_battery"


def test_the_size_is_read_once_its_disabled_sensor_is_enabled() -> None:
    facts = _facts("alphaess", **{"sensor.alphaess_battery_capacity": {"disabled": False}})

    assert facts.capacity_kwh == pytest.approx(10.1)


@pytest.mark.parametrize("dispatch, windows, expected", [
    ("0", "0", "free"), ("1", "0", "self_managed"), ("0", "1", "self_managed"), ("0", "3", "self_managed"),
    ("unavailable", "0", "unknown"),
])
def test_a_running_dispatch_or_the_apps_windows_are_not_the_free_state(dispatch: str, windows: str, expected: str) -> None:
    facts = _facts(
        "alphaess",
        **{
            "sensor.alphaess_dispatch_start": {"state": dispatch},
            "sensor.alphaess_charging_time_period_control": {"state": windows},
        },
    )

    assert facts.management.state == expected


def test_the_time_period_select_is_not_the_mode_that_is_read() -> None:
    # The select shares the sensor's key; its options are words.
    facts = _facts("alphaess", **{"select.alphaess_charging_time_period_control": {"state": "Enable Grid Charging"}})

    assert facts.management.state == "free"


def test_without_the_dispatch_sensor_the_mode_is_unknown() -> None:
    brand = BRANDS["alphaess"]
    entities = [item for item in _entities(brand) if not item.entity_id.endswith("dispatch_start")]
    battery = next(item for item in entities if item.entity_id == brand["battery"])

    assert battery_facts(battery, entities, manufacturer="AlphaESS").management.state == "unknown"


def test_the_battery_power_is_read_discharge_positive_sign_unverified_on_hardware() -> None:
    r = Registry()
    r.device("inv", model="SMILE-G3-S5", manufacturer="AlphaESS", entry="ae")
    for key in ("power_battery", "power_grid", "power_inverter_l1"):
        r.add("alphaess_modbus", f"inv_{key}", f"01jaess_{key}", device_class="power", unit="W", device="inv", entry="ae")

    [battery] = r.detect().batteries

    assert battery.entity_id == "sensor.inv_power_battery"
    assert battery.inverted is True and battery.discharge_entity_id is None


def test_the_coexistence_row_names_the_app_and_the_suppliers_dispatch() -> None:
    row = coexistence_for(platform="alphaess_modbus")

    assert row is not None and row.brand == "alphaess" and "time windows" in row.own_optimiser
    assert coexistence_for(platform="alphaess") is row
    assert any("Frank Energie" in name for name in row.aggregators)


def test_the_modbus_integration_is_a_hint_and_never_marks_the_battery_by_itself() -> None:
    [found] = outside_integrations({"alphaess_modbus"})

    assert found.strength == "hint"


# ---- the control (`commands.ALPHAESS_CONTROL`, alphaess_modbus v1.17.1 `769257a`) -------------------------------------

ENTRY = "01jaess00000000000000000"
#: Where each role is found (`<config entry id>_<key>`: switch.py line 202, number.py line 71, select.py line 48).
KEYS = {
    "dispatch": ("switch", f"{ENTRY}_dispatch"),
    "power": ("number", f"{ENTRY}_dispatch_power"),
    "soc": ("number", f"{ENTRY}_dispatch_cutoff_soc"),
    "duration": ("number", f"{ENTRY}_dispatch_duration"),
    "mode": ("select", f"{ENTRY}_dispatch_mode"),
    "pv_enabled": ("switch", f"{ENTRY}_dispatch_pv"),
}
#: The Dispatch Mode options and their register values (`const.py` `SELECT_REGISTERS`).
OPTIONS = {
    "Battery only Charges from PV (1)": 1, "State of Charge Control (2)": 2, "Load Following (3)": 3,
    "Maximise Output (4)": 4, "Normal Mode (5)": 5, "Optimise Consumption (6)": 6, "Maximise Consumption (7)": 7,
    "No Battery Charge (19)": 19,
}
#: The person's own Dispatch values found (the integration's defaults are 0 kW, 100 % and 120 min).
FOUND = {"power": -2.0, "soc": 90.0, "duration": 120.0}
FOUND_MODE = "Normal Mode (5)"


@dataclass
class Inverter(FakeBattery):
    """An Alpha ESS inverter behind `alphaess_modbus` 1.17.1 (see the module)."""

    now: datetime = T0
    house_kw: float = 1.5
    #: The integration's Inverter AC Limit: Dispatch Power's range is -limit..+limit.
    ac_limit_kw: float = 5.0
    #: The inverter ends a dispatch when the block's duration runs out after the last block.
    lease: bool = True
    #: The integration's own timer turns the switch off (the stop block) the duration after the last start; off: Home
    #: Assistant is down, only the inverter's own lease ends it.
    ha_timer: bool = True
    numbers: dict[str, float] = field(default_factory=lambda: dict(FOUND))
    option: str = FOUND_MODE
    switch: bool = False
    pv_enabled: str = "on"
    #: The dispatch registers 0x0880 (start), 0x0881 (power, W), 0x0885 (mode), 0x0886 (SoC, raw), 0x0887 (time, s).
    reg: dict[str, int] = field(default_factory=lambda: {"start": 0, "power": 0, "mode": 0, "soc": 0, "time": 90})
    block_at: datetime | None = None
    timer_at: datetime | None = None
    #: Every block written to 0x0880 (FC16) and every single register write (FC06), in order.
    blocks: list[dict[str, int]] = field(default_factory=list)
    single: list[tuple[str, int]] = field(default_factory=list)
    #: Every call dropped without an error (a link that stalls).
    lose_all: bool = False
    #: The inverter does not answer a lone write of 0x0885 (EMS V1.3.78): the select keeps the option (the cache the
    #: block carries) and its call raises; nothing re-fires a running dispatch.
    mode_unanswered: bool = False
    charged: list[float] = field(default_factory=list)

    def _fire(self, *, restart_timer: bool) -> None:
        """The switch's start sequence (`switch.py` `_start_dispatch`): the whole block from the integration's values."""
        mode = OPTIONS[self.option]
        block = {
            "start": 1, "power": int(32000 + self.numbers["power"] * 1000) - 32000, "mode": mode,
            "soc": int(self.numbers["soc"] / 0.392) if mode == 2 else 0, "time": int(self.numbers["duration"] * 60),
        }
        self.reg.update(block)
        self.blocks.append(block)
        self.block_at = self.now
        if restart_timer:
            self.timer_at = self.now + timedelta(seconds=block["time"])

    def _reset(self) -> None:
        """`coordinator.async_reset_dispatch`: the stop block."""
        block = {"start": 0, "power": 0, "mode": 0, "soc": 0, "time": 90}
        self.reg.update(block)
        self.blocks.append(block)
        self.block_at = None

    def _turn_on(self) -> None:
        self.switch = True
        self._fire(restart_timer=True)

    def at(self, now: datetime) -> Inverter:
        self.now = now
        if self.ha_timer and self.switch and self.timer_at is not None and now >= self.timer_at:
            # `_schedule_auto_off`: the switch off and the stop block.
            self.switch, self.timer_at = False, None
            self._reset()
        if (
            self.lease and self.reg["start"] == 1 and self.block_at is not None
            and (now - self.block_at).total_seconds() > self.reg["time"]
        ):
            self.reg["start"] = 0  # back to normal operation; the switch does not know
        self.charged.append(max(self.power_kw(), 0.0))
        return self

    def reads(self) -> dict[str, RoleRead]:
        start = str(self.reg["start"])
        mode = next((name for name, value in OPTIONS.items() if value == self.reg["mode"]), self.option)
        own = {
            "dispatch": "on" if self.switch else "off", "power": f"{self.numbers['power']:g}",
            "soc": f"{self.numbers['soc']:g}", "duration": f"{self.numbers['duration']:g}", "mode": mode,
            "pv_enabled": self.pv_enabled,
        }
        parts = {"dispatch": (start,), "power": (start, str(self.reg["power"]))}
        out: dict[str, RoleRead] = {}
        for role in self.control.roles:
            state = own[role.name]
            if role.compose is not None:
                state = role.compose(state, parts[role.name])
            bounds = (-self.ac_limit_kw, self.ac_limit_kw) if role.name == "power" else (None, None)
            out[role.name] = RoleRead(
                entity_id=f"{role.method}.alphaess_{role.name}", state=state, found=True, enabled=True,
                step=role.step, device_id=None, minimum=bounds[0], maximum=bounds[1],
            )
        return out

    def apply(self, op: Any) -> bool:
        self.writes.append(op)
        if self.lose_all:
            return True
        if op.method == "number":
            value = float(op.value)
            if op.role == "power" and not -self.ac_limit_kw <= value <= self.ac_limit_kw:
                return False  # Home Assistant refuses a value outside the number's range
            self.numbers[op.role] = value
            if self.switch:
                # `number.py` `_refire_if_active`: a duration restarts the whole start, the rest only the block.
                if op.role == "duration":
                    self._turn_on()
                else:
                    self._fire(restart_timer=False)
            return True
        if op.role == "mode":
            if op.value not in OPTIONS:
                return False
            self.option = str(op.value)
            if self.mode_unanswered:
                return False
            self.reg["mode"] = OPTIONS[self.option]
            self.single.append(("mode", OPTIONS[self.option]))
            if self.switch:
                self._turn_on()
            return True
        if op.role == "dispatch":
            if service_call("switch", op.entity_id, op.value)[1] == "turn_on":
                self._turn_on()
            elif self.switch:
                self.switch, self.timer_at = False, None
                self._reset()
            # Off while already off writes nothing (1.17.0).
            return True
        raise AssertionError(f"never written: {op.role}")

    def outside_dispatch(self, mode: int = 2, watts: int = -3000) -> None:
        """A supplier's cloud (or the person's own Force Charging) writes a dispatch of its own."""
        self.reg.update({"start": 1, "power": watts, "mode": mode, "time": 1800})
        self.block_at = self.now

    def power_kw(self, action: str | None = None, rate_kw: float = 0.0) -> float:
        """The battery's power (kW, + charging) from the inverter's registers, whatever the executor thinks."""
        if not self.obeys:
            return self.idle_kw
        if self.reg["start"] == 1:
            if self.reg["mode"] == 1:
                return 0.0  # no discharge; no sun in the fake to charge from
            if self.reg["mode"] == 2:
                return -self.reg["power"] / 1000.0
            return 0.0
        return -self.house_kw

    def management(self) -> Management:
        start = str(self.reg["start"])
        settings: dict[str, str | None] = {"dispatch": start, "time period control": "0"}
        if start == "0":
            return Management("free", "self_consumption", settings)
        return Management("self_managed", f"dispatch:{start}", settings)


def _plant(**kwargs: Any) -> tuple[Executor, Inverter]:
    return Executor(ALPHAESS_CONTROL), Inverter(ALPHAESS_CONTROL, {}, idle_kw=-1.5, **kwargs)


def _run(executor: Executor, plant: Inverter, start: datetime, looks: int, action: str | None, rate_kw: float = 0.0,
         **overrides: Any) -> tuple[datetime, list[StepResult]]:
    now = start
    results: list[StepResult] = []
    failed: tuple[str, ...] = ()
    for _ in range(looks):
        result = executor.step(
            inputs(plant.at(now), now, action, rate_kw, power_kw=plant.power_kw(), failed=failed, **overrides)
        )
        results.append(result)
        # A call that raised is known at the next look, as the shell tells it (`ExecInputs.failed`).
        failed = tuple(op.role for op in result.ops if not plant.apply(op))
        now += TICK
    return now, results


# --- the recipe ------------------------------------------------------------------------------------------------------


def test_the_recipe_is_the_integrations_generic_dispatch_field_tested_without_a_hardware_test_gate() -> None:
    control = ALPHAESS_CONTROL
    assert control in CONTROLS and control_for("alphaess") is control
    assert [role.name for role in control.roles] == ["dispatch", "power", "soc", "duration", "mode", "pv_enabled"]
    assert set(control.states) == {"hold", "grid_charge", "discharge_house"}, "no sale in the first recipe"
    # 2: a failed call to the Dispatch Mode is no finding (`Role.sent_by`).
    # Field-tested (owner, 2026-12-22): no tester sign-up or code, on alphaess_modbus 1.17.1 or later only.
    assert field_tested("alphaess") and not hardware_test_first("alphaess") and control.recipe_rev == 2
    assert [role.name for role in control.roles if role.sent_by == "dispatch"] == ["mode"]
    assert control.deadman_must_pass and control.command_role is None and control.stop_leads
    assert control.enter_order == ("duration", "soc", "power", "mode", "dispatch")
    assert control.restore_order == ("dispatch", "power", "mode", "soc", "duration")
    assert control.peak_first == {"hold": ("dispatch",), "grid_charge": ("dispatch",)}
    assert control.own_states == {"dispatch": frozenset({"1"})}
    assert NORMAL["alphaess"] == {"dispatch": "off"}
    # The panels are never turned off by a dispatch SpotNav sends: Dispatch PV Enabled is read, never written.
    pv = control.role("pv_enabled")
    assert not pv.restored and all("pv_enabled" not in {w.role for w in build(3.0, 300)} for build in control.states.values())
    assert control.grid_charge_phases == 1 and control.phase_control is None and control.import_limit is None
    assert control.write_cap("setpoint") == 500 and all(
        role.write_class == "setpoint" for role in control.roles if role.name != "pv_enabled"
    )
    # 300 s is the shortest duration the integration takes (`const.py`: Dispatch Duration, minutes, step 5).
    assert ALPHAESS_LEASE_S == 300.0 and control.role("duration").step == 5.0


def test_the_dispatch_ends_by_its_own_five_minute_lease_renewed_every_two_and_never_lifts_a_cap() -> None:
    expiry = ALPHAESS_CONTROL.expiry
    assert (expiry.kind, expiry.renewer, expiry.window_s, expiry.renewed_roles, expiry.renew_s) == (
        "device_lease", "spotnav", 300.0, ("dispatch",), 120,
    )
    assert expiry.evidence == "stated" and expiry.fallback_values == (("dispatch", "off"),)
    testable = {"slow": False, "fixed_charge": False}
    assert not gate.expiry_lifts(expiry, measured=True, **testable)
    assert gate.expiry_energy_kwh(expiry, 3.0) == pytest.approx(0.25)
    assert ALPHAESS_CONTROL.renewal_cap == 800 and 86400 // 120 < 800
    # The hardware test times it (the renewed switch is in the hold's own writes).
    assert BatteryControl._hardware_test_deadman(None, ALPHAESS_CONTROL) is expiry  # type: ignore[arg-type]


def test_every_role_is_the_integrations_key_and_nothing_else_of_it() -> None:
    roles = {role.name: role for role in ALPHAESS_CONTROL.roles}
    assert set(roles) == set(KEYS)
    for name, (domain, unique_id) in KEYS.items():
        assert [key for key, role in roles.items() if role.match.matches(domain, unique_id)] == [name]
    parts = [match for role in roles.values() for match in role.parts]
    for unique_id in (f"{ENTRY}_dispatch_start", f"{ENTRY}_dispatch_active_power"):
        assert any(match.matches("sensor", unique_id) for match in parts), unique_id
    # The integration's other switches, numbers, selects and buttons are never a role.
    for domain, key in (
        ("switch", "force_charging"), ("switch", "force_charging_hold"), ("switch", "force_discharging"),
        ("switch", "force_export"), ("switch", "force_import"), ("switch", "excess_export"),
        ("switch", "peak_shaving"), ("switch", "peak_shaving_charge"), ("number", "force_charging_power"),
        ("number", "force_charging_duration"), ("number", "force_charging_cutoff_soc"), ("number", "peak_shaving_power"),
        ("number", "discharging_cutoff_soc"), ("number", "charging_cutoff_soc"), ("number", "max_feed_to_grid"),
        ("select", "inverter_ac_limit"), ("select", "charging_discharging_settings"), ("sensor", "dispatch_mode"),
        ("sensor", "dispatch_time"), ("button", "dispatch_reset"), ("button", "sync_dispatch_state"),
    ):
        assert not any(role.match.matches(domain, f"{ENTRY}_{key}") for role in roles.values()), key
    # The card would offer each to enable (all are enabled by default in the integration).
    for match in (*(role.match for role in roles.values()), *parts):
        assert any(match.matches(domain, f"{ENTRY}_{key}") for domain, key in optin.ENABLE_KEYS["alphaess"]), match


def test_the_roles_are_found_on_the_alphaess_integration_only() -> None:
    def fact(platform: str, domain: str, key: str, state: str, device: str = "inv") -> EntityFact:
        return EntityFact(
            entity_id=f"{domain}.{platform}_{key}", platform=platform, unique_id=f"{platform.upper()}_{key}",
            device_id=device, config_entry_id=platform, state=state,
        )

    battery = fact("alphaess_modbus", "sensor", "power_battery", "-800")
    # Another integration with entities whose unique ids end in the same keys (a SolaX plugin, a YAML package).
    foreign = [fact("solax_modbus", domain, key, "on", device="other") for domain, key in KEYS.values()]
    reads = role_reads(ALPHAESS_CONTROL, [battery, *foreign], battery)
    assert reads == {}
    own = [fact("alphaess_modbus", domain, key.removeprefix(f"{ENTRY}_"), "off") for domain, key in KEYS.values()]
    own.append(fact("alphaess_modbus", "sensor", "dispatch_start", "0"))
    reads = role_reads(ALPHAESS_CONTROL, [battery, *foreign, *own], battery)
    assert set(reads) == set(KEYS) and all(read.entity_id.startswith(f"{domain}.alphaess_modbus_")
                                           for (domain, _key), read in zip(KEYS.values(), reads.values(), strict=True))
    assert reads["dispatch"].state == "off"


@pytest.mark.parametrize("switch, start, expected", [
    ("on", "1", "on"), ("off", "0", "off"), ("on", "0", None), ("off", "1", None), ("on", "unavailable", None),
    ("unavailable", "0", None),
])
def test_the_switch_reads_back_only_with_the_inverters_own_start_register(
    switch: str, start: str, expected: str | None,
) -> None:
    compose = ALPHAESS_CONTROL.role("dispatch").compose
    assert compose is not None and compose(switch, (start,)) == expected


def test_the_power_reads_back_from_the_inverters_block_while_a_dispatch_runs() -> None:
    compose = ALPHAESS_CONTROL.role("power").compose
    assert compose is not None
    assert compose("-3", ("1", "-3000")) == "-3" and compose("-3", ("1", "0")) == "0"
    # No dispatch: the integration's own value (nothing sent it yet).
    assert compose("-3", ("0", "0")) == "-3"
    assert compose("-3", ("unavailable", "-3000")) is None and compose("-3", ("1", "unknown")) is None


def test_a_grid_charge_is_bounded_by_the_dispatch_powers_own_range(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_battery_control import _bare_control  # noqa: PLC0415

    control = _bare_control("alphaess", {"dispatch_power": ("number.alphaess_dispatch_power", {"min": -3.0, "max": 3.0})},
                            monkeypatch)
    assert ALPHAESS_CONTROL.charge_power_bound == "power" and ALPHAESS_CONTROL.charge_power_bound_signed
    assert control._charge_entity_max_kw(ALPHAESS_CONTROL) == pytest.approx(3.0)
    assert control._within_charge_power(5.0) == pytest.approx(3.0) and control._within_charge_power(2.0) == 2.0


# --- the writes and their read-back ----------------------------------------------------------------------------------


def test_a_hold_writes_the_values_then_the_mode_then_the_switch_and_hands_back_as_found() -> None:
    executor, plant = _plant()
    now, results = _run(executor, plant, T0, 10, "hold")
    assert written(results) == [
        ("duration", 5.0), ("soc", 100.0), ("power", 0.0), ("mode", "Battery only Charges from PV (1)"),
        ("dispatch", "on"),
    ]
    # One block, sent by the switch: mode 1 at 0 W for 300 s; the mode's own register write came first (inert).
    assert plant.blocks == [{"start": 1, "power": 0, "mode": 1, "soc": 0, "time": 300}]
    assert plant.single == [("mode", 1)]
    assert plant.power_kw() == 0.0 and max(plant.charged) == 0.0 and executor.state.phase == "active"
    _now, results = _run(executor, plant, now, 10, "self_consume")
    # The dispatch stopped first (the stop block), then the person's own values back.
    assert written(results) == [
        ("dispatch", "off"), ("power", -2.0), ("mode", FOUND_MODE), ("soc", 90.0), ("duration", 120.0),
    ]
    assert plant.blocks[-1]["start"] == 0 and plant.reg["start"] == 0 and len(plant.blocks) == 2
    assert plant.numbers == FOUND and plant.option == FOUND_MODE and executor.state.phase == "idle"


def test_a_grid_charge_is_mode_2_at_the_rate_to_100_and_stops_first_on_the_hand_back() -> None:
    executor, plant = _plant()
    now, results = _run(executor, plant, T0, 10, "grid_charge", 3.0)
    assert written(results) == [
        ("duration", 5.0), ("soc", 100.0), ("power", -3.0), ("mode", "State of Charge Control (2)"),
        ("dispatch", "on"),
    ]
    assert plant.blocks == [{"start": 1, "power": -3000, "mode": 2, "soc": 255, "time": 300}]
    assert plant.power_kw() == 3.0
    seen = preview(ALPHAESS_CONTROL, inputs(Inverter(ALPHAESS_CONTROL, {}), T0, "grid_charge", 3.0))
    assert [(op.role, op.value) for op in seen.writes] == written(results)
    _now, results = _run(executor, plant, now, 10, "self_consume")
    assert written(results)[0] == ("dispatch", "off") and plant.reg["start"] == 0 and plant.power_kw() == -1.5


def test_a_rate_above_the_dispatch_powers_range_is_not_taken_and_starts_nothing() -> None:
    executor, plant = _plant(ac_limit_kw=3.0)
    _now, results = _run(executor, plant, T0, 12, "grid_charge", 4.0)
    assert plant.blocks == [] and plant.reg["start"] == 0 and max(plant.charged) == 0.0
    assert events(results, "hand_back")


def test_a_change_of_action_passes_only_through_states_that_take_nothing_from_the_grid() -> None:
    executor, plant = _plant()
    now, _results = _run(executor, plant, T0, 10, "hold")
    plant.blocks.clear()
    now, results = _run(executor, plant, now, 8, "grid_charge", 3.0)
    # The power first (mode 1 at -3 kW: the sun only), then the mode (the charge).
    assert written(results) == [("power", -3.0), ("mode", "State of Charge Control (2)")]
    assert [(block["mode"], block["power"]) for block in plant.blocks] == [(1, -3000), (2, -3000)]
    plant.blocks.clear()
    _now, results = _run(executor, plant, now, 8, "hold")
    # Back: the power to 0 first (mode 2 at 0 W: no charge), then mode 1.
    assert written(results) == [("power", 0.0), ("mode", "Battery only Charges from PV (1)")]
    assert [(block["mode"], block["power"]) for block in plant.blocks] == [(2, 0), (1, 0)]
    assert plant.power_kw() == 0.0


# --- a lone 0x0885 write the inverter does not answer (EMS V1.3.78) ---------------------------------------------------


def test_a_grid_charge_whose_mode_call_raises_still_sends_the_dispatch_in_mode_2_and_is_not_handed_back() -> None:
    """The plant's own case (22 Dec 2026): the select's call raised after the Modbus retries, yet the integration had
    kept the option, which the block carries. No finding: the mode reads back as kept, the switch follows."""
    executor, plant = _plant(mode_unanswered=True)
    _now, results = _run(executor, plant, T0, 12, "grid_charge", 3.0)
    assert written(results) == [
        ("duration", 5.0), ("soc", 100.0), ("power", -3.0), ("mode", "State of Charge Control (2)"),
        ("dispatch", "on"),
    ]
    assert plant.single == [], "the lone register write never took"
    assert plant.blocks == [{"start": 1, "power": -3000, "mode": 2, "soc": 255, "time": 300}]
    assert [event["reason"] for event in events(results, "call_failed_kept")] == ["mode"]
    assert not events(results, "not_taken") and not events(results, "hand_back")
    assert executor.state.phase == "active" and executor.state.action == "grid_charge"
    assert plant.power_kw() == 3.0


def test_the_hand_back_is_not_held_up_when_the_modes_restore_call_raises() -> None:
    executor, plant = _plant(mode_unanswered=True)
    now, _results = _run(executor, plant, T0, 12, "grid_charge", 3.0)
    _now, results = _run(executor, plant, now, 12, "self_consume")
    assert written(results) == [
        ("dispatch", "off"), ("power", -2.0), ("mode", FOUND_MODE), ("soc", 90.0), ("duration", 120.0),
    ]
    assert [event["reason"] for event in events(results, "call_failed_kept")] == ["mode"]
    assert not events(results, "not_taken") and not events(results, "restore_failed")
    assert events(results, "handed_back")
    state = executor.state
    assert state.phase == "idle" and state.blocked is None and not state.late and not state.retries
    assert plant.option == FOUND_MODE and plant.numbers == FOUND and plant.reg["start"] == 0


def test_a_mode_call_that_raises_under_a_running_dispatch_sends_the_block_again_with_the_mode_kept() -> None:
    """From a hold to a charge the dispatch runs: the select's own re-fire never comes after its write raised, so
    the switch is sent again at once (a renewal) and the block carries mode 2."""
    executor, plant = _plant(mode_unanswered=True)
    now, _results = _run(executor, plant, T0, 10, "hold")
    plant.blocks.clear()
    _now, results = _run(executor, plant, now, 8, "grid_charge", 3.0)
    assert written(results) == [("power", -3.0), ("mode", "State of Charge Control (2)"), ("dispatch", "on")]
    assert [(block["mode"], block["power"]) for block in plant.blocks] == [(1, -3000), (2, -3000)]
    assert not events(results, "not_taken") and not events(results, "hand_back")
    assert executor.state.phase == "active" and plant.power_kw() == 3.0


def test_a_mode_call_that_raises_and_keeps_nothing_is_still_not_taken_and_starts_nothing() -> None:
    """Where the option was not kept either, the mode never reads back: the write is not taken, the dispatch is never
    turned on, and the values found go back."""
    executor, plant = _plant(mode_unanswered=True)
    real_apply = plant.apply

    def lost(op: Any) -> bool:
        if op.role == "mode" and not op.restore:
            plant.writes.append(op)
            return False
        return real_apply(op)

    plant.apply = lost  # type: ignore[method-assign]
    _now, results = _run(executor, plant, T0, 20, "grid_charge", 3.0)
    assert ("dispatch", "on") not in written(results) and plant.blocks == [] and max(plant.charged) == 0.0
    assert [event.get("why") for event in events(results, "not_taken")] == ["no_read_back"]
    assert events(results, "hand_back")


def test_a_discharge_to_the_house_stops_the_dispatch_before_the_values_found_go_back_and_renews_nothing() -> None:
    # The person's own Dispatch values are a 5 kW grid charge: sent in a running dispatch they would charge from the
    # grid, so the dispatch is stopped first (`stop_leads`) and the values go back with none running.
    executor, plant = _plant(numbers={"power": -5.0, "soc": 100.0, "duration": 60.0})
    plant.option = "State of Charge Control (2)"
    now, _results = _run(executor, plant, T0, 10, "hold")
    plant.blocks.clear()
    _now, results = _run(executor, plant, now, 40, "discharge_house", 1.5)
    assert written(results)[0] == ("dispatch", "off") and set(written(results)[1:]) == {
        ("duration", 60.0), ("power", -5.0), ("mode", "State of Charge Control (2)"),
    }
    assert plant.blocks == [{"start": 0, "power": 0, "mode": 0, "soc": 0, "time": 90}], "only the stop block"
    assert not events(results, "renew") and max(plant.charged) == 0.0
    assert plant.reg["start"] == 0 and plant.power_kw() == -1.5 and executor.state.phase == "active"


def test_the_dispatch_is_renewed_every_two_minutes_by_the_switch_and_never_lapses() -> None:
    executor, plant = _plant()
    now, _results = _run(executor, plant, T0, 10, "hold")
    _now, results = _run(executor, plant, now, 120, "hold")  # twenty minutes
    renewals = [(op.role, op.value) for result in results for op in result.ops]
    assert len(renewals) in (9, 10) and set(renewals) == {("dispatch", "on")}
    assert executor.state.renewals_today == len(renewals) == len(events(results, "renew"))
    # Each renewal is the whole block again with its 300 s, and the integration's timer re-armed: never stopped.
    assert all(block == {"start": 1, "power": 0, "mode": 1, "soc": 0, "time": 300} for block in plant.blocks)
    assert plant.reg["start"] == 1 and plant.switch and not events(results, "lapsed")


def test_the_days_renewals_spent_hand_back_and_start_nothing_more_that_day() -> None:
    executor, plant = _plant()
    now, _results = _run(executor, plant, T0, 10, "hold")
    executor.state = replace(executor.state, renewals_today=ALPHAESS_CONTROL.renewal_cap or 0)
    now, results = _run(executor, plant, now, 20, "hold")
    assert events(results, "hand_back")[0]["reason"] == "renewal_cap" and plant.reg["start"] == 0
    _now, results = _run(executor, plant, now + timedelta(seconds=REARM_S), 3, "hold")
    assert written(results) == [] and executor.state.phase == "idle"


def test_spotnavs_own_stops_are_never_read_as_a_lapse_however_many_a_day() -> None:
    executor, plant = _plant()
    now, results = T0, []
    for _ in range(5):
        now, more = _run(executor, plant, now, 30, "hold")
        results += more
        now, more = _run(executor, plant, now, 30, "discharge_house", 1.5)
        results += more
    assert not events(results, "lapsed") and not events(results, "hand_back")
    assert executor.state.phase == "active" and executor.state.lapses_today == 0


def test_a_dispatch_that_lapses_by_itself_is_handed_back_and_blocked_as_a_change_outside_spotnav() -> None:
    executor, plant = _plant()
    now, _results = _run(executor, plant, T0, 10, "hold")
    plant.lose_all = True  # the renewals stall: the integration's timer and the inverter's lease end it
    now, results = _run(executor, plant, now, 60, "hold")
    assert plant.reg["start"] == 0 and not plant.switch and max(plant.charged) == 0.0
    plant.lose_all = False  # the link is back: the hand-back puts the values found back
    _now, more = _run(executor, plant, now, 60, "hold")
    results += more
    assert plant.numbers == FOUND and plant.reg["start"] == 0
    assert executor.state.phase == "blocked" and any(
        str(e["reason"]).startswith(("changed_outside_spotnav:dispatch", "write_not_taken"))
        for e in events(results, "hand_back")
    )


def test_with_home_assistant_down_the_inverter_ends_a_grid_charge_by_its_own_lease() -> None:
    executor, plant = _plant()
    now, _results = _run(executor, plant, T0, 10, "grid_charge", 3.0)
    assert plant.power_kw() == 3.0
    plant.ha_timer = False  # Home Assistant stopped: nothing renews, nothing turns the switch off
    for step in range(40):
        plant.at(now + timedelta(seconds=10 * step))
    assert plant.reg["start"] == 0 and plant.power_kw() == -1.5
    assert plant.switch, "the integration never knew"


def test_a_near_fuse_stops_the_dispatch_first_and_a_holds_peak_is_covered_by_the_inverters_own_operation() -> None:
    executor, plant = _plant()
    now, _results = _run(executor, plant, T0, 10, "grid_charge", 1.0)
    _now, results = _run(executor, plant, now, 6, "grid_charge", 1.0, headroom_a=0.5)
    assert events(results, "hand_back")[0]["reason"] == "fuse_headroom"
    assert [w for w in written(results) if w != ("dispatch", "on")][0] == ("dispatch", "off")
    assert plant.reg["start"] == 0 and plant.power_kw() == -1.5
    executor, plant = _plant()
    now, _results = _run(executor, plant, T0, 10, "hold")
    _now, results = _run(executor, plant, now, 30, "hold", headroom_a=1.2)
    assert events(results, "peak_cover")
    covered = written(results)[written(results).index(("dispatch", "off")):]
    assert ("dispatch", "on") not in covered, "a covered hold renews no dispatch"
    assert plant.reg["start"] == 0 and plant.power_kw() == -1.5


# --- another system's dispatch ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["hold", "grid_charge"])
def test_nothing_starts_over_someone_elses_dispatch(action: str) -> None:
    executor, plant = _plant()
    plant.outside_dispatch()
    _now, results = _run(executor, plant, T0, 4, action, 2.0)
    assert written(results) == [] and plant.blocks == [] and executor.state.phase == "idle"
    assert events(results, "not_started")[0]["reason"] == "self_managed:dispatch:1"
    # The adapter's own rule aside, the switch's read-back alone keeps it from starting.
    executor, plant = _plant()
    plant.outside_dispatch()
    _now, results = _run(executor, plant, T0, 4, action, 2.0, management=Management(
        "free", "self_consumption", {"dispatch": "0"}))
    assert written(results) == [] and events(results, "not_started")[0]["reason"] == "dispatch_running"


def test_nothing_starts_while_dispatch_pv_enabled_is_off() -> None:
    executor, plant = _plant(pv_enabled="off")
    _now, results = _run(executor, plant, T0, 4, "hold")
    assert written(results) == [] and events(results, "not_started")[0]["reason"] == "dispatch_pv_off"


def test_a_restart_mid_charge_waits_for_the_lease_and_puts_the_values_back() -> None:
    executor, plant = _plant()
    now, _results = _run(executor, plant, T0, 10, "grid_charge", 3.0)
    stored = executor.as_dict()
    again = Executor(
        ALPHAESS_CONTROL, Ledger.from_dict(stored["ledger"]), Monitor.from_dict(stored["monitor"]),
        state=ExecState.from_dict(stored["state"]),
    )
    # Home Assistant restarted: the switch comes back off (never resumed), the inverter's lease still runs.
    plant.switch, plant.timer_at = False, None
    again.restart(now)
    _now, results = _run(again, plant, now, 60, None, stopping="restart")
    assert plant.reg["start"] == 0 and plant.power_kw() == -1.5
    assert plant.numbers == FOUND and plant.option == FOUND_MODE and again.state.phase == "idle"
    assert ("dispatch", "on") not in written(results)


# --- the hardware test -----------------------------------------------------------------------------------------------


def _test_run(plant: Inverter, executor: Executor, *, looks: int = 400, house_kw: float = 1.5,
              headroom_a: float = 20.0) -> tuple[Any, list[StepResult], datetime]:
    """The hardware test's battery part as `BatteryControl.async_hardware_test_start` builds it, with the dead-man step
    `_hardware_test_deadman` names right after the hold, on the fake's own clock."""
    from custom_components.spotnav.battery.monitor import Capability  # noqa: PLC0415
    from custom_components.spotnav.battery.verify import (  # noqa: PLC0415
        TEST_CHARGE_SOC_MAX_PCT, Sample, Timing, Verification,
    )

    expiry = BatteryControl._hardware_test_deadman(None, ALPHAESS_CONTROL)  # type: ignore[arg-type]
    verification = Verification(
        executor, T0, firmware="V0.11.627", modes=(*gate.BATTERY_MODES, gate.MODE_EXPIRY),
        timing=Timing.quick(), stop_on_fail=True, charge_soc_max_pct=TEST_CHARGE_SOC_MAX_PCT, expiry=expiry,
        expiry_first=True,
    )
    capability = Capability(rated_charge_kw=5.0, rated_discharge_kw=5.0)
    now = T0
    results: list[StepResult] = []
    for _ in range(looks):
        power = plant.at(now).power_kw()
        grid = house_kw + power
        sample = Sample(power, 5.0, plant.soc_pct, house_kw, grid_kw=grid, headroom_a=headroom_a)
        action, rate = verification.command(now, sample, 5.0)
        result = executor.step(inputs(
            plant, now, action, rate, power_kw=power, house_deficit_kw=house_kw, headroom_a=headroom_a,
            grid_import_kw=max(grid, 0.0), expiry_probe=verification.expiry_probe(), charge_phases=1,
        ))
        results.append(result)
        for op in result.ops:
            plant.apply(op)
        verification.after(now, result, sample, capability)
        now += TICK
        if verification.done and executor.state.phase in ("idle", "blocked") and not result.ops:
            break
    return verification, results, now


def _outcomes(verification: Any) -> dict[str, Any]:
    return {mode: row["outcome"] for mode, row in verification.report()["modes"].items()}


def test_the_hardware_test_runs_hold_dead_man_charge_house_and_hand_back() -> None:
    executor, plant = _plant()
    verification, results, end = _test_run(plant, executor)
    assert _outcomes(verification) == {
        "hold": "obeyed", "expiry": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored",
    }
    assert list(_outcomes(verification)) == ["hold", "expiry", "charge", "discharge_house", "normal"]
    row = verification.report()["modes"]["expiry"]
    # Timed from the renewal it waited for: the dispatch ends five minutes after it, seen at the next look.
    assert row["window_s"] == 300.0 and 290.0 < row["fallback_s"] <= 390.0
    assert not events(results, "diverged") and not events(results, "external")
    assert gate.hardware_test_passed(verification.report(), deadman_required=True)
    assert plant.reg["start"] == 0 and not plant.switch and executor.state.phase == "idle"
    assert plant.numbers == FOUND and plant.option == FOUND_MODE
    assert end - T0 <= timedelta(minutes=25)


def test_a_dispatch_that_never_ends_by_itself_fails_the_dead_man_step_and_is_still_stopped() -> None:
    executor, plant = _plant(lease=False, ha_timer=False)
    verification, _results, _end = _test_run(plant, executor)
    assert _outcomes(verification)["expiry"] == "ignored"
    assert not gate.hardware_test_passed(verification.report(), deadman_required=True)
    assert plant.reg["start"] == 0 and not plant.switch
