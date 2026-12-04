"""Sungrow's control recipe (`commands.SUNGROW_CONTROL`, mkaiser's YAML Modbus package) through the executor against a
fake SH hybrid that does what the package's YAML and the protocol say: the recipe as data, a hold that is only a
limit, a forced charge that acts only in Forced mode, the hand-back's order (Stop while still in Forced mode), a
charge that keeps the fuse when Home Assistant stops (no dead-man), another system's command left alone and marked,
several inverters refused, the check before control in full and in the hardware test's quick timing, and the
package's entities found in Home Assistant's registry with no config entry. Nothing here has run on a device."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field, replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.spotnav.battery.adapters import SUNGROW, adapter_for
from custom_components.spotnav.battery.commands import (
    CONTROLS,
    NO_EXPIRY,
    SUNGROW_CONTROL,
    SUNGROW_EXPORT_CONTROL,
    control_for,
    field_tested,
    hardware_test_first,
    table,
)
from custom_components.spotnav.battery.executor import HEADROOM_MARGIN_A, REARM_S, Executor, preview
from custom_components.spotnav.battery.facts import Management, battery_facts
from custom_components.spotnav.battery.gate import grid_charge_cap_kw, mode_verdict
from custom_components.spotnav.battery.runtime import (
    BatteryShadow,
    package_plants,
    plant_entity_id,
    read_role_reads,
)
from custom_components.spotnav.const import CONF_BATTERY_AGGREGATE_POWER_ENTITY
from tests.battery_control_fakes import T0, FakeBattery, events, inputs, run, written
from tests.test_battery_facts import BRANDS, _entities

VOLTS = 400.0 / 3 ** 0.5
SELF = "Self-consumption mode (default)"
FORCED = "Forced mode"
STOP = "Stop (default)"
CHARGE = "Forced charge"
DISCHARGE = "Forced discharge"
#: The package's unique ids per role (template numbers and selects).
KEYS = {
    "ems_mode": ("select", "uid_ems_mode"),
    "forced_command": ("select", "uid_battery_forced_charge_discharge"),
    "forced_power": ("number", "uid_battery_forced_charge_discharge_power"),
    "max_discharge_power": ("number", "uid_battery_max_discharge_power"),
}
STATES = {"max_discharge_power": "5000", "forced_power": "0", "ems_mode": SELF, "forced_command": STOP}


@dataclass
class Hybrid(FakeBattery):
    """An SH hybrid as the package shows it. In self-consumption it covers the house up to its maximum discharge
    power; in Forced mode it does what the forced command says at the forced power (Stop: idle). A forced command
    written in self-consumption is taken by the register and ignored by the inverter. It keeps whatever it was last
    told (no dead-man)."""

    house_kw: float = 2.0
    #: Forced commands written while the plant was in self-consumption (taken by the register, ignored).
    ignored: list[str] = field(default_factory=list)
    #: The power the inverter charges at for the forced power it holds (a model that reads 13051 as % of its BDC
    #: rating charges at its full rating for anything over 100).
    percent: bool = False

    def apply(self, op: Any) -> bool:
        if op.role == "forced_command" and self.states["ems_mode"] == SELF and op.role not in self.drops:
            self.ignored.append(str(op.value))
        taken = super().apply(op)
        if op.method == "number" and op.role in self.states and taken and op.role not in self.drops:
            self.states[op.role] = str(int(float(op.value)))
        return taken

    def management(self) -> Management:
        settings = {"EMS mode": self.states["ems_mode"], "forced command": self.states["forced_command"]}
        if settings == {"EMS mode": SELF, "forced command": STOP}:
            return Management("free", "self_consumption", settings)
        reasons = [f"{label}:{state}" for label, state in settings.items() if state not in (SELF, STOP)]
        return Management("self_managed", ", ".join(reasons), settings)

    def power_kw(self, action: str | None = None, rate_kw: float = 0.0) -> float:
        """The battery's power (kW, + charging) from what the plant holds, whatever the executor thinks."""
        if not self.obeys:
            return self.idle_kw
        if self.states["ems_mode"] == FORCED:
            if self.states["forced_command"] == DISCHARGE:
                power = float(self.states["forced_power"])
                return -10.0 if self.percent and power > 100 else -power / 1000
            if self.states["forced_command"] != CHARGE:
                return 0.0
            power = float(self.states["forced_power"])
            return 10.0 if self.percent and power > 100 else power / 1000
        return -min(self.house_kw, float(self.states["max_discharge_power"]) / 1000)


def _as_found(plant: Hybrid) -> bool:
    return plant.states == STATES


def _plant(**kwargs: Any) -> tuple[Executor, Hybrid]:
    return Executor(SUNGROW_CONTROL), Hybrid(SUNGROW_CONTROL, dict(STATES), idle_kw=-2.0, **kwargs)


# --- the recipe ------------------------------------------------------------------------------------------------------


def test_the_recipe_is_a_discharge_limit_for_a_hold_and_a_forced_charge_in_forced_mode() -> None:
    control = SUNGROW_CONTROL
    assert control_for("sungrow") is control and control in CONTROLS and control.adapter is SUNGROW
    assert adapter_for("modbus", None, "sg_battery_power") is SUNGROW
    assert control.wanted("hold", 0.0) == {
        "max_discharge_power": 10.0, "forced_power": "<snapshot>", "ems_mode": "<snapshot>",
        "forced_command": "<snapshot>",
    }, "the number's 10 W minimum: 0 is refused by it"
    assert control.wanted("grid_charge", 2.345) == {
        "max_discharge_power": "<snapshot>", "forced_power": 2300.0, "ems_mode": FORCED, "forced_command": CHARGE,
    }, "W, rounded down to the number's 100 W step"
    # The inverter's own self-consumption covers the house, and normal is everything as found.
    assert all(value == "<snapshot>" for value in control.wanted("discharge_house", 2.0).values())
    assert all(value == "<snapshot>" for value in control.wanted("self_consume", 0.0).values())
    # A sale is Forced discharge at the rate, its power written first as for a charge; the hold stores the sun.
    assert control.wanted("export_discharge", 1.25) == {
        "max_discharge_power": "<snapshot>", "forced_power": 1200.0, "ems_mode": FORCED, "forced_command": DISCHARGE,
    }
    assert control.supports("export_discharge") and not control.hold_idle() and control.sale_step
    assert not control.export_signed_by_charge(), "one unsigned power: the command says the direction"
    rows = [row for row in table() if row["brand"] == "sungrow"]
    assert {row["action"] for row in rows} == {
        "hold", "grid_charge", "discharge_house", "export_discharge", "self_consume",
    }
    assert control.requires == (
        ("forced_command", frozenset({STOP}), "forced_command_left_standing"),
        ("ems_mode", frozenset({SELF}), "ems_mode_not_self_consumption"),
    )
    # SpotNav's own Forced mode and charge are its own while they run, on the selects and on their registers.
    assert control.own_states == {
        "EMS mode": frozenset({FORCED}), "forced command": frozenset({CHARGE, DISCHARGE}),
        "EMS mode register": frozenset({FORCED}), "forced command register": frozenset({CHARGE, DISCHARGE}),
    }
    assert SUNGROW_EXPORT_CONTROL.own_states == control.own_states and SUNGROW_EXPORT_CONTROL.recipe_rev == 3
    assert control.recipe_rev == 2


def test_every_role_is_the_packages_unique_id_with_the_inverter_suffix() -> None:
    roles = {role.name: role for role in SUNGROW_CONTROL.roles}
    assert set(roles) == set(KEYS)
    for name, (domain, unique_id) in KEYS.items():
        for suffix in ("", "_inv_1", "_inv_12"):
            assert [key for key, role in roles.items() if role.match.matches(domain, unique_id + suffix)] == [name]
    # Never a role: the External EMS heartbeat (no entity), the SoC limits, the backup reserve, the max charge power,
    # the export limit, the inverter's start/stop, the raw registers (read by the adapter, never written).
    for domain, unique_id in (
        ("number", "uid_battery_min_soc"), ("number", "uid_battery_max_soc"),
        ("number", "uid_battery_reserved_soc_for_backup"), ("number", "uid_battery_max_charge_power"),
        ("number", "uid_export_power_limit"), ("sensor", "sg_ems_mode_selection_raw"),
        ("sensor", "sg_battery_forced_charge_discharge_cmd_raw"), ("number", "uid_battery_forced_charge_discharge_power_x"),
        ("select", "uid_ems_mode_inv_x"), ("button", "uid_inverter_stop"),
    ):
        assert not any(role.match.matches(domain, unique_id) for role in roles.values()), unique_id


def test_no_dead_man_is_counted_on_and_the_whole_charge_is_on_one_phase() -> None:
    control = SUNGROW_CONTROL
    assert control.expiry == NO_EXPIRY and control.watchdog_roles == () and not control.expiry_by_action
    assert control.import_limit is None and control.autonomous_import is None and control.phase_control is None
    assert control.grid_charge_phases == 1 and control.output_type is None and not control.balanced_output
    assert control.command_role is None, "no expiry: a hand-back after a restart never leaves the command blind"
    assert control.write_cap("setpoint") == 500 and control.write_cap("setting") == 96
    assert {role.name: role.write_class for role in control.roles} == {
        "max_discharge_power": "setting", "forced_power": "setpoint", "ems_mode": "setpoint",
        "forced_command": "setpoint",
    }
    assert all(role.readback == "register" for role in control.roles) and not control.local_readback
    assert control.charge_power_bound == "forced_power"
    # Untested on a device: nothing is written until a person's hardware test passed on the plant's firmware.
    assert control.hardware_test_first and not control.field_tested and not field_tested("sungrow")
    assert hardware_test_first("sungrow")


# --- the writes and their read-back ----------------------------------------------------------------------------------


def test_a_hold_writes_the_discharge_limit_alone_and_leaves_self_consumption() -> None:
    executor, plant = _plant()
    now, results = run(executor, plant, T0, 6, "hold")
    assert written(results) == [("max_discharge_power", 10.0)]
    assert executor.state.phase == "active" and plant.power_kw() == pytest.approx(-0.01)
    assert plant.states["ems_mode"] == SELF and plant.ignored == []
    now, results = run(executor, plant, now, 6, "self_consume")
    assert written(results) == [("max_discharge_power", 5000.0)]
    assert _as_found(plant) and executor.state.phase == "idle"


def test_a_charge_writes_the_power_then_forced_mode_then_the_charge_each_read_back() -> None:
    executor, plant = _plant()
    now, results = run(executor, plant, T0, 8, "grid_charge", 1.0)
    assert written(results) == [("forced_power", 1000.0), ("ems_mode", FORCED), ("forced_command", CHARGE)]
    assert [len(result.ops) for result in results[:4]] == [1, 1, 1, 0], "one write a look, each read back first"
    assert len(events(results, "confirmed")) == 3
    assert plant.ignored == [], "no command is written in self-consumption"
    assert plant.power_kw() == 1.0 and executor.state.phase == "active"
    seen = preview(SUNGROW_CONTROL, inputs(Hybrid(SUNGROW_CONTROL, dict(STATES)), T0, "grid_charge", 1.0))
    assert [(op.role, op.value) for op in seen.writes] == written(results)
    assert [(op.role, op.value) for op in seen.restores] == [
        ("forced_command", STOP), ("ems_mode", SELF), ("forced_power", 0.0),
    ]
    # A lower rate is the power alone; a higher one too.
    now, results = run(executor, plant, now, 3, "grid_charge", 0.5)
    assert written(results) == [("forced_power", 500.0)] and plant.power_kw() == 0.5
    _now, results = run(executor, plant, now + timedelta(minutes=10), 3, "grid_charge", 1.5)
    assert written(results) == [("forced_power", 1500.0)]


def test_the_hand_back_stops_the_charge_in_forced_mode_first_then_self_consumption_then_the_power() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 8, "grid_charge", 1.0)
    now, results = run(executor, plant, now, 8, "self_consume")
    assert written(results) == [("forced_command", STOP), ("ems_mode", SELF), ("forced_power", 0.0)]
    assert all(op.restore for result in results for op in result.ops)
    assert _as_found(plant) and plant.ignored == [] and executor.state.phase == "idle"
    assert plant.management().state == "free", "back in its own self-consumption"
    # From a charge to a hold: the power that falls first (the charge only slows), the charge stopped, the hold's
    # limit, then self-consumption, which then runs under that limit at once.
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 8, "grid_charge", 1.0)
    _now, results = run(executor, plant, now, 10, "hold")
    assert written(results) == [
        ("forced_power", 0.0), ("forced_command", STOP), ("max_discharge_power", 10.0), ("ems_mode", SELF),
    ]
    assert plant.ignored == [] and executor.state.action == "hold" and plant.states["forced_command"] == STOP
    # A power found above the charge's rises only after Forced mode is left.
    executor, plant = _plant()
    plant.states["forced_power"] = "4000"
    now, _results = run(executor, plant, T0, 8, "grid_charge", 1.0)
    _now, results = run(executor, plant, now, 10, "self_consume")
    assert written(results) == [("forced_command", STOP), ("ems_mode", SELF), ("forced_power", 4000.0)]


def test_a_discharge_to_the_house_is_the_inverters_own_mode_and_writes_nothing() -> None:
    executor, plant = _plant()
    _now, results = run(executor, plant, T0, 6, "discharge_house", 2.0)
    assert written(results) == [] and executor.state.phase == "active" and plant.power_kw() == -2.0


def test_it_starts_only_in_self_consumption_and_never_over_a_command_left_standing() -> None:
    # An aggregator's VPP (forced discharge in VPP mode), an outside EMS, a forced mode set from the app.
    for mode, command in (("VPP", "Forced discharge"), ("External EMS", STOP), (FORCED, STOP), (FORCED, CHARGE)):
        executor, plant = _plant()
        plant.states.update(ems_mode=mode, forced_command=command)
        _now, results = run(executor, plant, T0, 3, "grid_charge", 1.0)
        assert written(results) == [], (mode, command)
        assert events(results, "not_started")[0]["reason"].startswith("self_managed:"), (mode, command)
        assert plant.states["ems_mode"] == mode and plant.states["forced_command"] == command
    # A command left at charge in self-consumption would run the moment Forced mode goes on.
    executor, plant = _plant()
    plant.states["forced_command"] = CHARGE
    _now, results = run(executor, plant, T0, 2, "hold", management=Management("free", "self_consumption", {}))
    assert written(results) == [] and events(results, "not_started")[0]["reason"] == "forced_command_left_standing"


def test_another_systems_mode_while_spotnav_charges_is_given_up_and_never_written_over() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 8, "grid_charge", 1.0)
    # The aggregator takes the plant: VPP and its own forced discharge.
    plant.states.update(ems_mode="VPP", forced_command="Forced discharge")
    _now, results = run(executor, plant, now, 40, "grid_charge", 1.0)
    assert events(results, "hand_back"), "SpotNav stops"
    assert ("ems_mode", SELF) not in written(results) and ("forced_command", STOP) not in written(results)
    assert plant.states["ems_mode"] == "VPP" and plant.states["forced_command"] == "Forced discharge"
    assert executor.state.phase != "active"
    # Only the mode taken: SpotNav's own charge command is taken off (it would run on under the other system), the
    # mode is left to it, and the power, which would rise only once the mode reads self-consumption, is left too.
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 8, "grid_charge", 1.0)
    plant.states["ems_mode"] = "VPP"
    _now, results = run(executor, plant, now, 40, "grid_charge", 1.0)
    assert written(results) == [("forced_command", STOP)]
    assert plant.states["ems_mode"] == "VPP" and executor.state.phase == "blocked"
    assert "ems_mode" in executor.state.given_up


def test_a_forced_mode_read_while_spotnav_acts_on_nothing_marks_the_battery_as_run_by_someone_else() -> None:
    def marked(settings: dict[str, str], acting: bool = False) -> bool:
        facts = replace(_package_facts(), management=Management("self_managed", "x", settings))
        return BatteryShadow._foreign_command(SimpleNamespace(spotnav_acting=lambda: acting), facts)  # type: ignore[arg-type]

    assert marked({"EMS mode": "VPP", "forced command": "Forced discharge"})
    assert marked({"EMS mode": "External EMS", "forced command": STOP})
    assert marked({"EMS mode": FORCED, "forced command": STOP})
    assert marked({"EMS mode": SELF, "forced command": CHARGE})
    assert marked({"EMS mode": SELF, "forced command": STOP, "EMS mode register": "VPP"})
    assert not marked({"EMS mode": SELF, "forced command": STOP})
    # SpotNav's own Forced mode while it acts is its own.
    assert not marked({"EMS mode": FORCED, "forced command": CHARGE}, acting=True)
    assert not marked({"EMS mode": FORCED, "forced command": DISCHARGE}, acting=True)
    assert marked({"EMS mode": FORCED, "forced command": DISCHARGE})


def test_a_near_fuse_stops_the_charge_in_one_look_and_a_holds_peak_is_covered_by_the_limit() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 8, "grid_charge", 1.0)
    _now, results = run(executor, plant, now, 1, "grid_charge", 1.0, headroom_a=0.5)
    assert written(results)[0] == ("forced_command", STOP)
    assert events(results, "hand_back")[0]["reason"] == "fuse_headroom"
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, "hold")
    _now, results = run(executor, plant, now, 2, "hold", headroom_a=1.2)
    assert written(results) == [("max_discharge_power", 5000.0)] and events(results, "peak_cover")


def test_a_charge_that_does_nothing_is_handed_back_and_left_as_found() -> None:
    executor, plant = _plant(obeys=False)
    _now, results = run(executor, plant, T0, 80, "grid_charge", 1.0)
    assert events(results, "hand_back")[0]["reason"] == "no_effect:grid_charge" and executor.state.phase == "blocked"
    assert _as_found(plant)


def test_a_limit_the_firmware_reset_is_not_taken_for_the_hold() -> None:
    """A firmware update has reset both limits to 100 W: 100 W is not the hold's 10 W."""
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, "hold")
    plant.states["max_discharge_power"] = "100"
    _now, results = run(executor, plant, now, 40, "hold")
    assert events(results, "external") and executor.state.phase != "active"


def test_a_hold_whose_battery_charges_from_the_grid_is_handed_back() -> None:
    """Someone else's forced charge, or an iSolarCloud forced charge window that no entity shows, under the hold."""
    from custom_components.spotnav.battery.executor import HOLD_CHARGE_S  # noqa: PLC0415

    assert SUNGROW_CONTROL.hold_grid_guard
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, "hold")
    looks = int(HOLD_CHARGE_S // 10) + 6
    _now, results = run(executor, plant, now, looks, "hold", power_kw=2.0, grid_import_kw=3.0)
    assert events(results, "hand_back")[0]["reason"].startswith("not_obeyed:hold")


def test_several_inverters_start_nothing() -> None:
    executor, plant = _plant()
    _now, results = run(executor, plant, T0, 3, "hold", plants=2)
    assert written(results) == [] and events(results, "not_started")[0]["reason"] == "several_plants"


def test_the_rearm_after_a_hand_back_holds_for_sungrow_too() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 8, "grid_charge", 1.0)
    now, _results = run(executor, plant, now, 8, "self_consume")
    _now, results = run(executor, plant, now, 2, "hold")
    assert written(results) == []
    _now, results = run(executor, plant, now + timedelta(seconds=REARM_S), 4, "hold")
    assert written(results) == [("max_discharge_power", 10.0)]


# --- the fuse with Home Assistant stopped ----------------------------------------------------------------------------


def test_a_charge_keeps_the_fuse_when_home_assistant_stops_all_on_one_phase() -> None:
    """The inverter keeps a forced charge (no dead-man): the cap takes the whole charge on the phase the house peaks."""
    peaks = {"L1": 6.0, "L2": 9.0, "L3": 4.0}
    for fuse_a in (16.0, 20.0, 25.0):
        cap = grid_charge_cap_kw(fuse_a, 400.0, margin_a=HEADROOM_MARGIN_A, cars_a=0.0, house_peak_kw=None,
                                 plant_phases=SUNGROW_CONTROL.grid_charge_phases, house_phase_peaks_a=peaks)
        assert cap is not None and max(peaks.values()) + cap * 1000 / VOLTS <= fuse_a - HEADROOM_MARGIN_A + 1e-9
    cap = grid_charge_cap_kw(16.0, 400.0, margin_a=HEADROOM_MARGIN_A, cars_a=0.0, house_peak_kw=None,
                             plant_phases=1, house_phase_peaks_a=peaks)
    executor, plant = _plant()
    run(executor, plant, T0, 8, "grid_charge", cap)
    charge_a = float(plant.states["forced_power"]) / VOLTS
    assert max(peaks.values()) + charge_a <= 16.0 - HEADROOM_MARGIN_A
    assert plant.states["ems_mode"] == FORCED and plant.states["forced_command"] == CHARGE, "nothing ends it"


# --- the check before control and the hardware test ------------------------------------------------------------------


def test_the_verification_runs_every_mode_and_leaves_the_plant_as_found() -> None:
    from tests.test_battery_verify import _outcomes, _verify  # noqa: PLC0415

    for quick in (False, True):
        executor, plant = _plant()
        verification = _verify(executor, plant, quick=quick)
        assert verification.done, quick
        assert _outcomes(verification) == {
            "hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"
        }, quick
        assert verification.report()["brand"] == "sungrow"
        assert _as_found(plant) and plant.ignored == [] and executor.state.phase == "idle"
    executor, plant = _plant(obeys=False)
    outcomes = _outcomes(_verify(executor, plant, looks=600))
    assert outcomes["hold"] in ("ignored", "aborted:no_effect:hold") and _as_found(plant)


@dataclass
class _Reverting(Hybrid):
    """A plant whose Forced mode falls back to self-consumption by itself a few looks into the charge (as an EMS mode
    set by hand has been seen to): the charge stops with it, so it fails safe."""

    after_looks: int = 2
    looks_forced: int = 0
    reverts: str = "ems_mode"

    def power_kw(self, action: str | None = None, rate_kw: float = 0.0) -> float:
        if self.states["ems_mode"] == FORCED and self.states["forced_command"] == CHARGE:
            self.looks_forced += 1
            if self.looks_forced > self.after_looks:
                self.states[self.reverts] = SELF if self.reverts == "ems_mode" else STOP
                self.looks_forced = 0
        return super().power_kw(action, rate_kw)


@pytest.mark.parametrize("reverts", ["ems_mode", "forced_command"])
def test_the_hardware_test_names_a_forced_mode_or_command_the_plant_turned_back(reverts: str) -> None:
    from tests.test_battery_verify import _outcomes, _verify  # noqa: PLC0415

    for quick in (True, False):
        executor = Executor(SUNGROW_CONTROL)
        plant = _Reverting(SUNGROW_CONTROL, dict(STATES), idle_kw=-2.0, reverts=reverts)
        outcomes = _outcomes(_verify(executor, plant, quick=quick, looks=600))
        assert outcomes["hold"] == "obeyed", quick
        assert outcomes["charge"] == f"aborted:plant_reverted:{reverts}", (quick, outcomes)
        assert mode_verdict(outcomes["charge"]) == "fail"
        assert plant.states["ems_mode"] == SELF and plant.states["forced_command"] == STOP


def test_the_hardware_test_fails_a_forced_power_read_as_a_share_of_the_rating() -> None:
    """Some models take 13051 as % of the BDC rating: the test's charge then runs at the full rating, far over what
    was asked, and the step fails by the runaway rule; the plant is handed back."""
    from tests.test_battery_verify import _outcomes, _verify  # noqa: PLC0415

    executor, plant = _plant(percent=True)
    outcomes = _outcomes(_verify(executor, plant, quick=True, looks=600))
    assert outcomes["charge"].startswith("aborted:not_obeyed:grid_charge"), outcomes
    assert mode_verdict(outcomes["charge"]) == "fail"
    assert plant.states["ems_mode"] == SELF and plant.states["forced_command"] == STOP


# --- the package in Home Assistant's registry ------------------------------------------------------------------------


def _package_facts():
    entities = _entities(BRANDS["sungrow"])
    return battery_facts(entities[0], entities, manufacturer=None, power_kw=-1.0)


def test_the_raw_registers_catch_a_mode_the_select_shows_as_its_default() -> None:
    """The selects show a register value their map does not know as their default; the raw registers do not."""
    brand = copy.deepcopy(BRANDS["sungrow"])
    brand["entities"] += [
        {"entity_id": "sensor.ems_mode_selection_raw", "unique_id": "sg_ems_mode_selection_raw", "platform": "modbus",
         "device": None, "state": "8", "unit": None, "device_class": None, "disabled": False},
        {"entity_id": "sensor.battery_forced_charge_discharge_cmd_raw",
         "unique_id": "sg_battery_forced_charge_discharge_cmd_raw", "platform": "modbus", "device": None,
         "state": "204", "unit": None, "device_class": None, "disabled": False},
    ]
    entities = _entities(brand)
    facts = battery_facts(entities[0], entities, manufacturer=None, power_kw=-1.0)
    assert facts.management.state == "self_managed" and facts.management.reason == "EMS mode register:8"
    assert facts.management.settings["forced command register"] == STOP
    for raw, name in (("0", SELF), ("2", FORCED), ("4", "VPP")):
        brand["entities"][-2]["state"] = raw
        entities = _entities(brand)
        facts = battery_facts(entities[0], entities, manufacturer=None, power_kw=-1.0)
        assert facts.management.settings["EMS mode register"] == name
        assert facts.management.state == ("free" if raw == "0" else "self_managed")


_CONTROLS = (
    ("select", "template", "uid_ems_mode", "ems_mode", SELF, {}),
    ("select", "template", "uid_battery_forced_charge_discharge", "battery_forced_charge_discharge", STOP, {}),
    ("number", "template", "uid_battery_forced_charge_discharge_power", "battery_forced_charge_discharge_power", "0",
     {"min": 0, "max": 5000, "step": 100, "unit_of_measurement": "W"}),
    ("number", "template", "uid_battery_max_discharge_power", "battery_max_discharge_power", "5000",
     {"min": 10, "max": 5000, "step": 100, "unit_of_measurement": "W"}),
)


def _register(hass: HomeAssistant, *suffixes: str) -> None:
    registry = er.async_get(hass)
    for suffix in suffixes:
        for row in BRANDS["sungrow"]["entities"]:
            domain, object_id = row["entity_id"].split(".", 1)
            if domain == "select":
                continue
            entry = registry.async_get_or_create(
                domain, row["platform"], row["unique_id"] + suffix, suggested_object_id=object_id + suffix
            )
            hass.states.async_set(entry.entity_id, row["state"], {"unit_of_measurement": row["unit"]} if row["unit"] else {})
        for domain, platform, unique_id, object_id, state, attributes in _CONTROLS:
            entry = registry.async_get_or_create(
                domain, platform, unique_id + suffix, suggested_object_id=object_id + suffix
            )
            hass.states.async_set(entry.entity_id, state, attributes)
    # Another Modbus device's number beside them.
    other = registry.async_get_or_create("number", "template", "uid_pool_pump_power", suggested_object_id="pool")
    hass.states.async_set(other.entity_id, "300")


async def test_the_controls_are_found_in_the_registry_without_a_config_entry(hass: HomeAssistant) -> None:
    _register(hass, "")
    config = {CONF_BATTERY_AGGREGATE_POWER_ENTITY: "sensor.battery_power"}
    reads = read_role_reads(hass, config, SUNGROW_CONTROL)
    assert {name: read.entity_id for name, read in reads.items()} == {
        "ems_mode": "select.ems_mode", "forced_command": "select.battery_forced_charge_discharge",
        "forced_power": "number.battery_forced_charge_discharge_power",
        "max_discharge_power": "number.battery_max_discharge_power",
    }
    assert reads["ems_mode"].state == SELF and all(read.enabled for read in reads.values())
    # The charge bound reads the forced power number's own maximum.
    assert plant_entity_id(hass, config, SUNGROW_CONTROL.role("forced_power").match) == (
        "number.battery_forced_charge_discharge_power"
    )
    assert package_plants(hass, config, SUNGROW_CONTROL) == 1


async def test_each_inverters_controls_are_its_own_and_several_inverters_are_counted(hass: HomeAssistant) -> None:
    _register(hass, "_inv_1", "_inv_2")
    config = {CONF_BATTERY_AGGREGATE_POWER_ENTITY: "sensor.battery_power_inv_2"}
    reads = read_role_reads(hass, config, SUNGROW_CONTROL)
    assert {read.entity_id for read in reads.values()} == {
        "select.ems_mode_inv_2", "select.battery_forced_charge_discharge_inv_2",
        "number.battery_forced_charge_discharge_power_inv_2", "number.battery_max_discharge_power_inv_2",
    }
    assert package_plants(hass, config, SUNGROW_CONTROL) == 2
    # Not a package's battery: always one.
    assert package_plants(hass, {CONF_BATTERY_AGGREGATE_POWER_ENTITY: "sensor.none"}, SUNGROW_CONTROL) == 1


# --- the sale --------------------------------------------------------------------------------------------------------


def test_a_sale_writes_the_power_then_forced_mode_then_the_discharge_and_hands_back_stop_first() -> None:
    executor, plant = _plant(house_kw=0.5)
    now, results = run(executor, plant, T0, 8, "export_discharge", 1.0)
    assert written(results) == [("forced_power", 1000.0), ("ems_mode", FORCED), ("forced_command", DISCHARGE)]
    assert len(events(results, "confirmed")) == 3 and plant.ignored == []
    assert plant.power_kw() == -1.0 and executor.state.phase == "active"
    # A lower rate first lowers the power, a higher one too, both read back.
    now, results = run(executor, plant, now, 3, "export_discharge", 0.6)
    assert written(results) == [("forced_power", 600.0)]
    now, results = run(executor, plant, now, 8, "self_consume")
    assert written(results) == [("forced_command", STOP), ("ems_mode", SELF), ("forced_power", 0.0)]
    assert _as_found(plant) and plant.ignored == [] and executor.state.phase == "idle"


def test_a_change_between_sale_and_charge_never_runs_a_command_above_its_rate() -> None:
    # Sale at 3 kW to a charge at 1 kW: the power falls first (the sale only slows), then the command.
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 8, "export_discharge", 3.0)
    now, results = run(executor, plant, now, 6, "grid_charge", 1.0)
    assert written(results) == [("forced_power", 1000.0), ("forced_command", CHARGE)]
    # A charge at 1 kW to a sale at 2 kW: the command first at the lower power, then the power rises.
    now, results = run(executor, plant, now + timedelta(minutes=10), 6, "export_discharge", 2.0)
    assert written(results) == [("forced_command", DISCHARGE), ("forced_power", 2000.0)]
    # A sale ends into a hold: the power falls first, Stop, the limit, then self-consumption.
    _now, results = run(executor, plant, now + timedelta(minutes=20), 10, "hold")
    assert written(results) == [
        ("forced_power", 0.0), ("forced_command", STOP), ("max_discharge_power", 10.0), ("ems_mode", SELF),
    ]


def test_another_systems_command_under_spotnavs_sale_is_given_up() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 8, "export_discharge", 1.0)
    plant.states.update(ems_mode="VPP")
    _now, results = run(executor, plant, now, 40, "export_discharge", 1.0)
    assert events(results, "hand_back") and plant.states["ems_mode"] == "VPP"
    assert ("ems_mode", SELF) not in written(results)


def test_the_sale_opens_only_on_its_own_step_and_other_brands_are_unchanged() -> None:
    from custom_components.spotnav.battery.commands import SOLIS_CONTROL  # noqa: PLC0415
    from custom_components.spotnav.battery.gate import Options, allowed_actions  # noqa: PLC0415
    from custom_components.spotnav.battery.verify import supported_modes  # noqa: PLC0415

    options = Options(mode="max_profit")

    def report(**outcomes: str) -> dict[str, Any]:
        return {"modes": {name: {"outcome": outcome} for name, outcome in outcomes.items()}}

    base = {"hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"}
    # Sungrow: the house step alone never opens the sale; its own step does.
    assert "export_discharge" not in allowed_actions(report(**base), options, export_needs_sale=True)
    assert "export_discharge" in allowed_actions(report(**base, sale="obeyed"), options, export_needs_sale=True)
    assert "export_discharge" not in allowed_actions(
        report(**base, sale="not_judgeable:export_cap"), options, export_needs_sale=True
    )
    assert "export_discharge" not in allowed_actions(
        report(**base, sale="obeyed"), Options(mode="self_consumption"), export_needs_sale=True
    )
    # Every other brand: as before, the house step opens it, and no sale step is ever run or waited for.
    assert "export_discharge" in allowed_actions(report(**base), options)
    for control in CONTROLS:
        assert ("sale" in supported_modes(control)) == (control.brand in ("sungrow", "fronius", "emaldo_local")), control.brand
        assert control.sale_step == (control.brand in ("sungrow", "fronius", "emaldo_local")), control.brand
    assert "sale" not in supported_modes(SOLIS_CONTROL) and SOLIS_CONTROL.supports("export_discharge")


def test_the_routine_runs_the_sale_step_only_when_named_and_judges_it_against_the_rate() -> None:
    from tests.test_battery_verify import _outcomes, _verify  # noqa: PLC0415

    for quick in (False, True):
        executor, plant = _plant()
        verification = _verify(
            executor, plant, quick=quick, modes=("hold", "charge", "discharge_house", "sale"), looks=600,
            sale_house_kw=0.3,
        )
        outcomes = _outcomes(verification)
        assert outcomes == {
            "hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "sale": "obeyed", "normal": "restored",
        }, (quick, outcomes)
        assert verification.report()["modes"]["sale"]["rate_kw"] == 1.0
        assert _as_found(plant) and executor.state.phase == "idle"
    # Not named (another brand's run, or a run before this one): no sale step at all.
    executor, plant = _plant()
    assert "sale" not in _outcomes(_verify(executor, plant, quick=True))


def test_the_sale_step_fails_by_name_on_a_revert_or_a_power_far_over_the_rate() -> None:
    from tests.test_battery_verify import _outcomes, _verify  # noqa: PLC0415

    @dataclass
    class _SaleReverting(Hybrid):
        looks_forced: int = 0

        def power_kw(self, action: str | None = None, rate_kw: float = 0.0) -> float:
            if self.states["ems_mode"] == FORCED and self.states["forced_command"] == DISCHARGE:
                self.looks_forced += 1
                if self.looks_forced > 2:
                    self.states["ems_mode"] = SELF
            return super().power_kw(action, rate_kw)

    executor = Executor(SUNGROW_CONTROL)
    plant = _SaleReverting(SUNGROW_CONTROL, dict(STATES), idle_kw=-2.0)
    outcomes = _outcomes(_verify(executor, plant, quick=True, modes=("hold", "sale"), looks=600))
    assert outcomes["sale"] == "aborted:plant_reverted:ems_mode" and mode_verdict(outcomes["sale"]) == "fail"
    assert plant.states["forced_command"] == STOP and plant.states["ems_mode"] == SELF
    executor, plant = _plant(percent=True)
    outcomes = _outcomes(_verify(executor, plant, quick=True, modes=("hold", "sale"), looks=600))
    assert outcomes["sale"] == "aborted:not_obeyed:export_discharge:over" and mode_verdict(outcomes["sale"]) == "fail"
    assert plant.states["ems_mode"] == SELF and plant.states["forced_command"] == STOP
    # A failed sale step fails the hardware test; one not judgeable leaves it open but passes the rest.
    from custom_components.spotnav.battery.gate import hardware_test_passed  # noqa: PLC0415
    from custom_components.spotnav.battery.verify import supported_modes  # noqa: PLC0415

    base = {"hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"}
    supported = supported_modes(SUNGROW_CONTROL)
    for sale, passed in (("obeyed", True), ("not_judgeable:export_cap", True), (outcomes["sale"], False)):
        modes = {name: {"outcome": outcome} for name, outcome in {**base, "sale": sale}.items()}
        assert hardware_test_passed({"modes": modes}, supported) is passed, sale


def test_the_hardware_tests_steps_show_the_sale_only_where_it_runs() -> None:
    from custom_components.spotnav.hardware_test import SALE_STEP, battery_missing, battery_steps  # noqa: PLC0415

    plain = {"modes": {"hold": {"outcome": "obeyed"}}}
    assert [row["step"] for row in battery_steps(plain, None, False)] == ["hold", "charge", "discharge", "hand_back"]
    sale = {"modes": {"hold": {"outcome": "obeyed"}, "sale": {"outcome": "aborted:plant_reverted:ems_mode"}}}
    rows = battery_steps(sale, None, False)
    assert [row["step"] for row in rows] == ["hold", "charge", "discharge", SALE_STEP[0], "hand_back"]
    assert rows[3]["status"] == "failed" and rows[3]["reason"] == "plant_reverted:ems_mode"
    assert battery_missing([{"mode": "sale", "outcome": "aborted:plant_reverted:ems_mode"}], rows) == [
        {"step": "sale", "reason": "plant_reverted:ems_mode"},
    ]


@pytest.mark.parametrize("house_kw", [0.6, 0.9, 1.2])
def test_a_sale_the_plant_ignores_while_it_covers_the_house_never_passes(house_kw: float) -> None:
    """A plant that ignores the Forced discharge and goes on covering a house of 0.6-1.2 kW puts out about the sale's
    1 kW anyway: that shows no export. The step passes only where the house takes well under the rate."""
    from tests.test_battery_verify import _outcomes, _verify  # noqa: PLC0415

    @dataclass
    class _IgnoresSale(Hybrid):
        def power_kw(self, action: str | None = None, rate_kw: float = 0.0) -> float:
            if self.states["ems_mode"] == FORCED and self.states["forced_command"] == DISCHARGE:
                return -min(self.house_kw, float(self.states["max_discharge_power"]) / 1000)
            return super().power_kw(action, rate_kw)

    executor = Executor(SUNGROW_CONTROL)
    plant = _IgnoresSale(SUNGROW_CONTROL, dict(STATES), idle_kw=-2.0, house_kw=house_kw)
    outcome = _outcomes(_verify(executor, plant, quick=True, modes=("hold", "sale"), looks=600, house_kw=house_kw))["sale"]
    assert mode_verdict(outcome) != "pass", outcome


def test_the_sale_is_bounded_by_the_forced_powers_maximum_as_the_charge_is(monkeypatch: pytest.MonkeyPatch) -> None:
    """The forced power is one number for both directions: its maximum (the package's battery maximum) bounds a sale
    as it bounds a charge."""
    from types import SimpleNamespace  # noqa: PLC0415

    from custom_components.spotnav.battery.control import BatteryControl  # noqa: PLC0415
    from tests import battery_patch  # noqa: PLC0415

    entity_id = "number.uid_battery_forced_charge_discharge_power"
    battery_patch.patch(
        monkeypatch, "plant_entity_id",
        lambda _hass, _config, match: entity_id if match.matches("number", entity_id.split(".", 1)[1]) else None,
    )
    states = {entity_id: SimpleNamespace(attributes={"min": 0, "max": 3000})}
    control = BatteryControl.__new__(BatteryControl)
    control.hass = SimpleNamespace(states=SimpleNamespace(get=states.get))  # type: ignore[assignment]
    control.site = SimpleNamespace(config={})  # type: ignore[assignment]
    control.facts = SimpleNamespace(brand="sungrow", control_brand="sungrow")  # type: ignore[assignment]
    control.executor = None
    control._look_id, control._charge_bound = 0, None
    assert control._within_charge_power(9.0) == pytest.approx(3.0)
    assert control._within_sale_power(9.0) == pytest.approx(3.0) and control._within_sale_power(2.0) == 2.0
    # A recipe whose sale writes no bounded role (Marstek sells nothing; Fronius has no bound): unchanged.
    control.facts = SimpleNamespace(brand="fronius", control_brand="fronius")  # type: ignore[assignment]
    assert control._within_sale_power(9.0) == 9.0
