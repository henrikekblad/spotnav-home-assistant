"""Fronius's control recipe (`commands.FRONIUS_CONTROL`, core `fronius` over Modbus) through the executor against a
fake Gen24 that does what core's source says (home-assistant/core `d33dfe3a`): the limits in % of WChaMax acting only
while their switch is on, a negative limit forcing the other direction, a pair of enabled limits summing below 0
refused (`coordinator._refused_battery_limits`), grid charging read and never written. The recipe as data, each
action's writes and their order, every change of action without a refused pair, the rating as read, the hand-back,
the fuse with Home Assistant stopped (core's revert option is no lift), the check before control in both timings and
the gate. Nothing here has run on a device."""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any

import pytest

from custom_components.spotnav.battery import gate, optin
from custom_components.spotnav.battery.adapters import FRONIUS, adapter_for
from custom_components.spotnav.battery.commands import (
    CONTROLS,
    FRONIUS_CONTROL,
    FRONIUS_REVERT_S,
    SETPOINT_WRITES_UNSTATED,
    control_for,
    field_tested,
    hardware_test_first,
    pct_of_rated,
    table,
)
from custom_components.spotnav.battery.executor import HEADROOM_MARGIN_A, REARM_S, Executor, Op, preview
from custom_components.spotnav.battery.facts import BatteryFacts, Management
from custom_components.spotnav.battery.gate import grid_charge_cap_kw, shadow_default
from tests import battery_control_fakes
from tests.battery_control_fakes import T0, FakeBattery, events, inputs, written

VOLTS = 400.0 / 3 ** 0.5
#: Core's unique ids, `<inverter id>-modbus-<key>`, per role.
INVERTER = "123456789"
KEYS = {
    "charge_limit": ("number", f"{INVERTER}-modbus-battery_charge_power_limit"),
    "discharge_limit": ("number", f"{INVERTER}-modbus-battery_discharge_power_limit"),
    "charge_limit_on": ("switch", f"{INVERTER}-modbus-battery_charge_power_limit_enabled"),
    "discharge_limit_on": ("switch", f"{INVERTER}-modbus-battery_discharge_power_limit_enabled"),
    "grid_charging": ("switch", f"{INVERTER}-modbus-battery_grid_charging"),
}
STATES = {
    "charge_limit": "100", "discharge_limit": "100", "charge_limit_on": "off", "discharge_limit_on": "off",
    "grid_charging": "on",
}
#: WChaMax (kW): the base of both limits.
RATED_KW = 6.0


@dataclass
class Gen24(FakeBattery):
    """A Gen24 as core `fronius` shows it. With both limit switches off it runs its own self-consumption: it covers
    the house (less the sun) and stores a surplus, each up to WChaMax. A switch on applies its limit: a positive one
    caps that direction at its share of WChaMax, a negative one forces the other direction at least that fast (a
    forced charge only with grid charging on). Core refuses a write that would leave both limits enabled summing
    below 0, with an error and nothing written."""

    house_kw: float = 2.0
    sun_kw: float = 0.0
    rated_kw: float | None = RATED_KW
    #: Where the rating came from (`facts.sources["rated_charge"]`).
    rating_source: str = "sensor.inverter_battery_power_limit_reference"
    #: Writes core refused (a pair summing below 0).
    refused: list[Op] = field(default_factory=list)
    #: The base the inverter's own shares are of (kW): WChaMax, unless a test makes the rating read differ from it.
    base_kw: float = RATED_KW

    def apply(self, op: Any) -> bool:
        after = dict(self.states)
        if op.method == "switch":
            after[op.role] = "on" if op.value in (True, "on") else "off"
        elif op.method == "number":
            after[op.role] = f"{float(op.value):g}"
        if (
            after["charge_limit_on"] == "on" and after["discharge_limit_on"] == "on"
            and float(after["charge_limit"]) + float(after["discharge_limit"]) < 0
        ):
            self.writes.append(op)
            self.refused.append(op)
            return False
        taken = super().apply(op)
        if op.method == "number" and taken and op.role not in self.drops:
            self.states[op.role] = f"{float(op.value):g}"
        return taken

    def management(self) -> Management:
        settings = {"charge limit": self.states["charge_limit_on"], "discharge limit": self.states["discharge_limit_on"]}
        on = [label for label, state in settings.items() if state == "on"]
        if not on:
            return Management("free", "self_consumption", settings)
        return Management("self_managed", f"{on[0]}:on", settings)

    def power_kw(self, action: str | None = None, rate_kw: float = 0.0) -> float:
        """The battery's power (kW, + charging) from what the inverter holds, whatever the executor thinks."""
        if not self.obeys:
            return self.idle_kw
        top = self.base_kw
        charge_on, discharge_on = self.states["charge_limit_on"] == "on", self.states["discharge_limit_on"] == "on"
        charge, discharge = float(self.states["charge_limit"]), float(self.states["discharge_limit"])
        if discharge_on and discharge < 0 and self.states["grid_charging"] == "on":
            # A forced charge at least that fast; the sun may add to it, up to the charge limit where it is on.
            forced = max(-discharge / 100 * top, self.sun_kw - self.house_kw)
            return min(forced, charge / 100 * top) if charge_on else forced
        if charge_on and charge < 0:
            # A forced discharge at least that fast, more if the house needs it and the discharge limit allows.
            out = max(-charge / 100 * top, self.house_kw - self.sun_kw)
            return -min(out, max(discharge, 0.0) / 100 * top) if discharge_on else -min(out, top)
        need = self.house_kw - self.sun_kw
        if need > 0:
            return -min(need, top * (max(discharge, 0.0) / 100 if discharge_on else 1.0))
        return min(-need, top * (max(charge, 0.0) / 100 if charge_on else 1.0))

    def facts(self, power_kw: float) -> BatteryFacts:
        return BatteryFacts(
            battery_entity_id="sensor.solarnet_power_battery", integration="fronius", brand="fronius",
            soc_pct=self.soc_pct, power_kw=power_kw, rated_charge_kw=self.rated_kw, rated_discharge_kw=self.rated_kw,
            firmware="1.39.5-1", on_grid=None, management=self.management(),
            sources={"rated_charge": self.rating_source},
        )


def run(executor: Executor, plant: Gen24, start: Any, looks: int, action: str | None, rate_kw: float = 0.0,
        **overrides: Any) -> Any:
    """`battery_control_fakes.run` with the person's acknowledgement that SpotNav's limits override the web UI's own
    strategy (`BrandControl.strategy_unread`), as the card asks for it first."""
    return battery_control_fakes.run(executor, plant, start, looks, action, rate_kw, **({"takeover": True} | overrides))


def _plant(**kwargs: Any) -> tuple[Executor, Gen24]:
    return Executor(FRONIUS_CONTROL), Gen24(FRONIUS_CONTROL, dict(STATES), idle_kw=-2.0, **kwargs)


# --- the recipe ------------------------------------------------------------------------------------------------------


def test_the_recipe_is_one_limit_and_its_switch_per_action() -> None:
    control = FRONIUS_CONTROL
    assert control_for("fronius") is control and control in CONTROLS and control.adapter is FRONIUS
    assert adapter_for("fronius", "Fronius") is FRONIUS
    assert control.wanted("hold", 0.0) == {
        "charge_limit": "<snapshot>", "discharge_limit": 0.0, "charge_limit_on": "<snapshot>",
        "discharge_limit_on": True,
    }, "grid charging is never part of a state: it is not restored, nor written"
    # The rate as a negative share of WChaMax, rounded down (1 kW of 6 kW is 16 %, 0.96 kW), at most 100 %, and the
    # charge limit at the same share as its cap.
    charge = control.wanted("grid_charge", 1.0, rated_kw=RATED_KW)
    assert (charge["discharge_limit"], charge["charge_limit"]) == (-16.0, 16.0)
    assert charge["discharge_limit_on"] is True and charge["charge_limit_on"] is True
    assert control.rising_first == ("charge_limit", "discharge_limit")
    assert control.wanted("grid_charge", 9.0, rated_kw=RATED_KW)["discharge_limit"] == -100.0
    assert control.wanted("grid_charge", 0.01, rated_kw=RATED_KW)["discharge_limit"] == -1.0
    # A rate of nothing is a hold, never -0 % or a force at the minimum share.
    assert control.wanted("grid_charge", 0.0, rated_kw=RATED_KW) == control.wanted("hold", 0.0)
    # Without a rating the share stays unresolved: the charge does not start.
    assert control.unresolved(control.wanted("grid_charge", 1.0)) == "rated_unknown"
    assert control.wanted("discharge_house", 2.0) == {
        "charge_limit": 0.0, "discharge_limit": "<snapshot>", "charge_limit_on": True,
        "discharge_limit_on": "<snapshot>",
    }
    assert all(value == "<snapshot>" for value in control.wanted("self_consume", 0.0).values())
    # A sale is the grid charge mirrored: the charge limit at minus the share (a forced discharge) with the discharge
    # limit at the same share as its cap; opened only by its own hardware-test step. The hold stores the sun.
    sale = control.wanted("export_discharge", 1.0, rated_kw=RATED_KW)
    assert sale == {"charge_limit": -16.0, "discharge_limit": 16.0, "charge_limit_on": True, "discharge_limit_on": True}
    assert control.wanted("export_discharge", 9.0, rated_kw=RATED_KW)["charge_limit"] == -100.0
    assert control.wanted("export_discharge", 0.0, rated_kw=RATED_KW) == control.wanted("hold", 0.0)
    assert control.unresolved(control.wanted("export_discharge", 1.0)) == "rated_unknown"
    assert control.supports("export_discharge") and control.sale_step and not control.hold_idle()
    assert control.peak_first["export_discharge"] == ("charge_limit_on",) and control.recipe_rev == 3
    rows = [row for row in table() if row["brand"] == "fronius"]
    assert {row["action"] for row in rows} == {
        "hold", "grid_charge", "discharge_house", "export_discharge", "self_consume",
    }
    assert [(rule.label, rule.free) for rule in FRONIUS.modes] == [
        ("charge limit", frozenset({"off"})), ("discharge limit", frozenset({"off"})),
    ]
    assert control.own_states == {"charge limit": frozenset({"on"}), "discharge limit": frozenset({"on"})}
    assert control.strategy_unread, "web-UI schedules and the Energy Cost Assistant cannot be read"


def test_a_negative_power_is_a_negative_share_and_a_positive_one_as_before() -> None:
    from custom_components.spotnav.battery.commands import _resolve  # noqa: PLC0415

    assert _resolve(pct_of_rated(1.0), None, 6.0) == 16.0
    assert _resolve(pct_of_rated(-1.0), None, 6.0) == -16.0
    assert _resolve(pct_of_rated(-0.001), None, 6.0) == -1.0 and _resolve(pct_of_rated(0.0), None, 6.0) == 1.0
    assert _resolve(pct_of_rated(-60.0), None, 6.0) == -100.0
    assert _resolve(pct_of_rated(-1.0), None, None) == pct_of_rated(-1.0)


def test_every_role_is_cores_key_and_the_card_offers_each() -> None:
    roles = {role.name: role for role in FRONIUS_CONTROL.roles}
    assert set(roles) == set(KEYS)
    for name, (domain, unique_id) in KEYS.items():
        assert [key for key, role in roles.items() if role.match.matches(domain, unique_id)] == [name]
    # Never a role: the reserve, the AC power limit and its switch, the storage's own sensors.
    for domain, unique_id in (
        ("number", f"{INVERTER}-modbus-battery_minimum_reserve"), ("number", f"{INVERTER}-modbus-ac_power_limit"),
        ("switch", f"{INVERTER}-modbus-ac_power_limit_enabled"), ("sensor", "BATSERIAL1-state_of_charge"),
        ("sensor", f"{INVERTER}-modbus-battery_power_limit_reference"),
    ):
        assert not any(role.match.matches(domain, unique_id) for role in roles.values()), unique_id
    for role in roles.values():
        assert any(
            role.match.matches(domain, f"{INVERTER}-modbus-{key}") for domain, key in optin.ENABLE_KEYS["fronius"]
        )
    assert not roles["grid_charging"].restored
    assert all(role.restored_below == (0.0, 100.0) for name, role in roles.items() if role.method == "number")


def test_the_revert_timer_is_cores_and_never_lifts_a_cap() -> None:
    control = FRONIUS_CONTROL
    expiry = control.expiry
    assert (expiry.kind, expiry.renewer, expiry.window_s, expiry.integration) == (
        "device_deadman", "integration", FRONIUS_REVERT_S, "fronius"
    )
    # SpotNav renews nothing (core's heartbeat does), and a person's hardware test cannot time it.
    assert control.watchdog_roles == () and control.renewal_cap is None and not expiry.silence
    assert not gate.deadman_testable(expiry, slow=False, fixed_charge=False)
    for measured in (False, True):
        assert not gate.expiry_lifts(expiry, measured=measured, slow=False, fixed_charge=False)
    assert gate.expiry_note(expiry, measured=False) == "continues while HA runs"
    assert gate.expiry_energy_kwh(expiry, 3.0) is None
    assert control.import_limit is None and control.autonomous_import is None and control.phase_control is None
    assert control.grid_charge_phases == 1 and control.output_type is None
    assert control.write_cap("setpoint") == SETPOINT_WRITES_UNSTATED and control.write_cap("setting") == 96
    assert {role.name for role in control.roles if role.write_class == "setpoint"} == {
        "charge_limit", "discharge_limit", "charge_limit_on", "discharge_limit_on",
    }
    assert all(role.readback == "register" for role in control.roles) and not control.local_readback


def test_nothing_is_written_until_a_hardware_test_passed() -> None:
    assert FRONIUS_CONTROL.hardware_test_first and not FRONIUS_CONTROL.field_tested
    assert hardware_test_first("fronius") and not field_tested("fronius")
    assert shadow_default(field_tested=False, beta=False)


# --- the writes and their read-back ----------------------------------------------------------------------------------


def test_a_hold_writes_the_discharge_limit_then_its_switch_and_hands_back_switch_first() -> None:
    executor, plant = _plant()
    now, results = run(executor, plant, T0, 6, "hold")
    assert written(results) == [("discharge_limit", 0.0), ("discharge_limit_on", True)]
    assert [len(result.ops) for result in results[:3]] == [1, 1, 0], "one write a look, each read back first"
    assert executor.state.phase == "active" and plant.power_kw() == 0.0
    plant.sun_kw = 3.0
    assert plant.power_kw() == 1.0, "the sun is still stored"
    plant.sun_kw = 0.0
    now, results = run(executor, plant, now, 6, "self_consume")
    assert written(results) == [("discharge_limit_on", "off"), ("discharge_limit", 100.0)]
    assert plant.states == STATES and executor.state.phase == "idle" and plant.refused == []


def test_a_grid_charge_is_the_discharge_limit_below_0_with_the_charge_limit_as_its_cap() -> None:
    executor, plant = _plant()
    now, results = run(executor, plant, T0, 10, "grid_charge", 1.0)
    # The forced charge (-p) and its cap (+p): the pair sums to 0, which core accepts.
    assert written(results) == [
        ("charge_limit", 16.0), ("discharge_limit", -16.0), ("charge_limit_on", True), ("discharge_limit_on", True),
    ]
    assert plant.power_kw() == pytest.approx(0.96) and executor.state.phase == "active" and plant.refused == []
    # The sun cannot take the charge above the rate.
    plant.sun_kw = 6.0
    assert plant.power_kw() == pytest.approx(0.96)
    plant.sun_kw = 0.0
    seen = preview(FRONIUS_CONTROL, inputs(Gen24(FRONIUS_CONTROL, dict(STATES)), T0, "grid_charge", 1.0, takeover=True))
    assert [(op.role, op.value) for op in seen.writes] == written(results)
    assert [(op.role, op.value) for op in seen.restores] == [
        ("discharge_limit_on", "off"), ("charge_limit_on", "off"), ("discharge_limit", 100.0), ("charge_limit", 100.0),
    ]
    # A lower rate: the limit that rises first (the force eases before the cap comes down), never a refused pair.
    now, results = run(executor, plant, now, 5, "grid_charge", 0.5)
    assert written(results) == [("discharge_limit", -8.0), ("charge_limit", 8.0)]
    assert plant.power_kw() == pytest.approx(0.48) and plant.refused == []
    # A higher one (after the dwell): the cap first.
    now, results = run(executor, plant, now, 400, "grid_charge", 2.0)
    assert written(results) == [("charge_limit", 33.0), ("discharge_limit", -33.0)]
    assert plant.power_kw() == pytest.approx(1.98) and plant.refused == []
    # Handed back: the switches first (the forced charge ends at once), then the limits as found.
    now, results = run(executor, plant, now, 10, "self_consume")
    assert written(results) == [
        ("discharge_limit_on", "off"), ("charge_limit_on", "off"), ("discharge_limit", 100.0), ("charge_limit", 100.0),
    ]
    assert plant.states == STATES and plant.refused == []


def test_a_discharge_to_the_house_caps_the_charge_at_0_and_stores_nothing() -> None:
    executor, plant = _plant(sun_kw=3.0)
    _now, results = run(executor, plant, T0, 6, "discharge_house", 2.0)
    assert written(results) == [("charge_limit", 0.0), ("charge_limit_on", True)]
    assert plant.power_kw() == 0.0, "a sun surplus is not stored"
    plant.sun_kw = 0.0
    assert plant.power_kw() == -2.0


def test_no_change_of_action_ever_asks_core_for_a_refused_pair() -> None:
    """Every action after every other, and back: the values are written before their switches and a rising limit
    before a falling one, so no moment has both on below 0 (core would refuse with a bare Modbus error)."""
    actions = (
        ("hold", 0.0), ("grid_charge", 2.0), ("discharge_house", 2.0), ("grid_charge", 1.0),
        ("export_discharge", 2.0), ("export_discharge", 1.0),
    )
    for first, second in itertools.permutations(actions, 2):
        if first[0] == second[0]:
            continue
        executor, plant = _plant()
        now, _results = run(executor, plant, T0, 8, *first)
        assert executor.state.action == first[0], (first, second)
        now, results = run(executor, plant, now, 10, *second)
        assert executor.state.action == second[0] and executor.state.phase == "active", (first, second)
        assert plant.refused == [], (first, second, written(results))
        now, _results = run(executor, plant, now, 10, "self_consume")
        assert plant.states == STATES and plant.refused == [], (first, second)


def test_a_negative_limit_found_behind_its_switch_is_handed_back_as_no_limit() -> None:
    found = STATES | {"discharge_limit": "-50"}
    executor, plant = Executor(FRONIUS_CONTROL), Gen24(FRONIUS_CONTROL, dict(found))
    now, results = run(executor, plant, T0, 6, "hold")
    assert events(results, "restore_replaced")[0]["reason"] == "discharge_limit"
    now, results = run(executor, plant, now, 6, "self_consume")
    assert plant.states["discharge_limit"] == "100" and plant.states["discharge_limit_on"] == "off"


def test_it_never_starts_over_a_limit_someone_else_left_on() -> None:
    for switch, why in (("charge_limit_on", "charge_limit_in_force"), ("discharge_limit_on", "discharge_limit_in_force")):
        executor, plant = _plant()
        plant.states[switch] = "on"
        _now, results = run(executor, plant, T0, 3, "hold")
        assert written(results) == [] and executor.state.phase == "idle"
        # Read as the inverter run by someone else, and refused by the recipe's own rule were it not.
        assert events(results, "not_started")[0]["reason"].startswith("self_managed:")
        free = Management("free", "self_consumption", {"charge limit": "off", "discharge limit": "off"})
        _now, results = run(executor, plant, T0, 3, "hold", management=free)
        assert written(results) == [] and events(results, "not_started")[0]["reason"] == why


def test_a_grid_charge_waits_for_grid_charging_which_it_never_sets() -> None:
    executor, plant = _plant()
    plant.states["grid_charging"] = "off"
    _now, results = run(executor, plant, T0, 3, "grid_charge", 1.0)
    assert written(results) == [] and events(results, "not_started")[0]["reason"] == "grid_charging_off"
    executor, plant = _plant()
    plant.states["grid_charging"] = "off"
    _now, results = run(executor, plant, T0, 6, "hold")
    assert written(results) == [("discharge_limit", 0.0), ("discharge_limit_on", True)]
    assert all(op.role != "grid_charging" for op in plant.writes)


def test_the_share_is_of_the_rating_as_read_never_of_a_learnt_one() -> None:
    # A learnt rating (WChaMax unread) below the real one would ask for more than the rate.
    executor, plant = _plant(rated_kw=3.0, rating_source="learned")
    _now, results = run(executor, plant, T0, 3, "grid_charge", 1.0)
    assert written(results) == [] and events(results, "not_started")[0]["reason"] == "rated_unknown"
    # A hold needs no rating.
    _now, results = run(executor, plant, T0, 4, "hold")
    assert written(results) == [("discharge_limit", 0.0), ("discharge_limit_on", True)]
    # The rating lost mid-charge: the next change of rate hands back instead of writing a share of nothing.
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, "grid_charge", 2.0)
    assert plant.states["discharge_limit"] == "-33"
    plant.rated_kw, plant.rating_source = 3.0, "learned"
    _now, results = run(executor, plant, now, 6, "grid_charge", 1.0)
    assert events(results, "hand_back")[0]["reason"] == "rated_unknown"
    assert all(not isinstance(value, str) or value in ("on", "off") for _role, value in written(results))
    assert plant.states["discharge_limit_on"] == "off"


def test_a_near_fuse_hands_back_in_one_look_and_a_holds_peak_is_covered_by_the_switch() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, "grid_charge", 1.0)
    _now, results = run(executor, plant, now, 1, "grid_charge", 1.0, headroom_a=0.5)
    assert written(results)[0] == ("discharge_limit_on", "off")
    assert events(results, "hand_back")[0]["reason"] == "fuse_headroom"
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, "hold")
    _now, results = run(executor, plant, now, 2, "hold", headroom_a=1.2)
    assert written(results)[0] == ("discharge_limit_on", "off") and events(results, "peak_cover")


def test_a_charge_that_does_nothing_is_handed_back_and_left_as_found() -> None:
    # The web UI's "Battery charging from other sources" off cannot be read: the battery simply does not charge.
    executor, plant = _plant(obeys=False)
    _now, results = run(executor, plant, T0, 80, "grid_charge", 1.0)
    assert events(results, "hand_back")[0]["reason"] == "no_effect:grid_charge" and executor.state.phase == "blocked"
    assert plant.states == STATES


def test_the_rearm_after_a_hand_back_holds_for_fronius_too() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, "grid_charge", 1.0)
    now, _results = run(executor, plant, now, 6, "self_consume")
    _now, results = run(executor, plant, now, 2, "hold")
    assert written(results) == []
    _now, results = run(executor, plant, now + timedelta(seconds=REARM_S), 4, "hold")
    assert written(results)[0] == ("discharge_limit", 0.0) and replace(executor.state).action == "hold"


# --- the fuse with Home Assistant stopped ----------------------------------------------------------------------------


def test_a_charge_keeps_the_fuse_when_home_assistant_stops_all_on_one_phase() -> None:
    """Core's revert option ends a limit an hour after Home Assistant stops, if it is on: no lift either way, the cap
    takes the whole charge on the phase the house peaks."""
    peaks = {"L1": 6.0, "L2": 9.0, "L3": 4.0}
    cap = grid_charge_cap_kw(16.0, 400.0, margin_a=HEADROOM_MARGIN_A, cars_a=0.0, house_peak_kw=None,
                             plant_phases=FRONIUS_CONTROL.grid_charge_phases, house_phase_peaks_a=peaks)
    assert cap is not None and cap > 0
    executor, plant = _plant()
    run(executor, plant, T0, 6, "grid_charge", cap)
    charge_a = plant.power_kw() * 1000 / VOLTS
    assert charge_a <= cap * 1000 / VOLTS + 1e-9, "a share rounded down never charges above the rate"
    assert max(peaks.values()) + charge_a <= 16.0 - HEADROOM_MARGIN_A + 1e-9


# --- the check before control and the hardware test ------------------------------------------------------------------


def test_without_the_persons_acknowledgement_nothing_is_written() -> None:
    executor, plant = _plant()
    _now, results = run(executor, plant, T0, 3, "hold", takeover=False)
    assert written(results) == [] and events(results, "not_started")[0]["reason"] == "strategy_unread"


def test_the_verification_runs_every_mode_and_leaves_the_battery_as_found(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests import test_battery_verify  # noqa: PLC0415
    from tests.test_battery_verify import _outcomes, _verify  # noqa: PLC0415

    monkeypatch.setattr(test_battery_verify, "inputs", lambda *args, **kwargs: inputs(*args, takeover=True, **kwargs))

    for quick in (False, True):
        executor, plant = _plant()
        verification = _verify(executor, plant, quick=quick)
        assert verification.done, quick
        assert _outcomes(verification) == {
            "hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"
        }, quick
        assert verification.report()["brand"] == "fronius"
        assert plant.states == STATES and plant.refused == [] and executor.state.phase == "idle", quick
    executor, plant = _plant(obeys=False)
    outcomes = _outcomes(_verify(executor, plant, looks=600))
    assert outcomes["hold"] in ("ignored", "aborted:no_effect:hold") and plant.states == STATES


# --- the sale --------------------------------------------------------------------------------------------------------


def test_a_sale_is_the_charge_limit_below_0_with_the_discharge_limit_as_its_cap_and_hands_back_its_stop_first() -> None:
    executor, plant = _plant(house_kw=0.5)
    now, results = run(executor, plant, T0, 10, "export_discharge", 1.0)
    # The values first (a value behind a switch that is off does nothing), then the switches: the pair sums to 0.
    assert written(results) == [
        ("charge_limit", -16.0), ("discharge_limit", 16.0), ("charge_limit_on", True), ("discharge_limit_on", True),
    ]
    assert executor.state.phase == "active" and plant.refused == []
    assert plant.power_kw() == pytest.approx(-0.96), "the share rounded down: never more than the rate"
    # A house above the rate is not covered beyond it: the cap holds the battery at the rate, whatever the house.
    plant.house_kw = 5.0
    assert plant.power_kw() == pytest.approx(-0.96)
    plant.house_kw = 0.5
    seen = preview(
        FRONIUS_CONTROL, inputs(Gen24(FRONIUS_CONTROL, dict(STATES)), T0, "export_discharge", 1.0, takeover=True)
    )
    assert [(op.role, op.value) for op in seen.writes] == written(results)
    assert [(op.role, op.value) for op in seen.restores] == [
        ("charge_limit_on", "off"), ("discharge_limit_on", "off"), ("discharge_limit", 100.0), ("charge_limit", 100.0),
    ]
    # A higher rate (the cap first), a lower one (the force eases first): never a refused pair.
    now, results = run(executor, plant, now, 6, "export_discharge", 2.0)
    assert written(results) == [("discharge_limit", 33.0), ("charge_limit", -33.0)]
    assert plant.power_kw() == pytest.approx(-1.98) and plant.refused == []
    now, results = run(executor, plant, now + timedelta(minutes=10), 6, "export_discharge", 0.5)
    assert written(results) == [("charge_limit", -8.0), ("discharge_limit", 8.0)]
    assert plant.power_kw() == pytest.approx(-0.48) and plant.refused == []
    # Handed back: the forced discharge's switch first, then the cap's, then the limits as found.
    now, results = run(executor, plant, now, 10, "self_consume")
    assert written(results) == [
        ("charge_limit_on", "off"), ("discharge_limit_on", "off"), ("discharge_limit", 100.0), ("charge_limit", 100.0),
    ]
    assert plant.states == STATES and plant.refused == [] and executor.state.phase == "idle"


def test_a_change_between_sale_and_charge_never_forces_both_ways_nor_above_either_rate() -> None:
    """Both limits stay on: the one that rises is written first, so the moment between is two caps (the battery's own
    self-consumption, at most the larger rate) and never a pair core refuses."""
    for first, second, expected in (
        (("grid_charge", 1.0), ("export_discharge", 2.0), [("discharge_limit", 33.0), ("charge_limit", -33.0)]),
        (("export_discharge", 2.0), ("grid_charge", 1.0), [("charge_limit", 16.0), ("discharge_limit", -16.0)]),
    ):
        executor, plant = _plant(house_kw=0.5)
        now, _results = run(executor, plant, T0, 10, *first)
        powers: list[float] = []
        results = []
        now += timedelta(minutes=10)
        for _ in range(8):
            now, step = run(executor, plant, now, 1, *second)
            results.extend(step)
            powers.append(plant.power_kw())
        assert written(results) == expected, (first, second)
        assert executor.state.action == second[0] and plant.refused == [], (first, second)
        assert all(-1.98 - 1e-9 <= power <= 0.96 + 1e-9 for power in powers), (first, second, powers)
    # From a sale to a hold or the house, the forced discharge's switch goes off first.
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 10, "export_discharge", 2.0)
    _now, results = run(executor, plant, now + timedelta(minutes=10), 10, "hold")
    assert written(results)[0] == ("charge_limit_on", "off") and plant.refused == []
    assert plant.power_kw() == 0.0


def test_a_near_fuse_hands_a_sale_back_with_its_stop_first() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 10, "export_discharge", 1.0)
    _now, results = run(executor, plant, now, 1, "export_discharge", 1.0, headroom_a=0.5)
    assert events(results, "hand_back") and written(results)[0] == ("charge_limit_on", "off")


def test_another_writer_under_spotnavs_sale_is_given_up_and_not_written_over() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 10, "export_discharge", 1.0)
    # Someone (an automation, evcc) puts the charge limit elsewhere while the sale runs.
    plant.states["charge_limit"] = "50"
    _now, results = run(executor, plant, now, 40, "export_discharge", 1.0)
    assert ("charge_limit", -16.0) not in written(results)
    assert plant.states["charge_limit"] == "50" and plant.refused == []


def test_a_sale_at_the_export_cap_never_puts_out_more_than_the_cap() -> None:
    cap = gate.export_discharge_cap_kw(
        16.0, 400.0, margin_a=HEADROOM_MARGIN_A, phase_export_a=(9.0, 4.0, 0.0), battery_share_a=0.0, plant_phases=1,
    )
    slot, _why = gate.restricted(("export_discharge", 6.0, None), {"export_discharge"}, None, cap)
    assert slot is not None and slot[1] == pytest.approx(cap)
    executor, plant = _plant(house_kw=0.0)
    run(executor, plant, T0, 10, "export_discharge", slot[1])
    assert 0 < -plant.power_kw() <= cap + 1e-9, "a share rounded down never puts out more than the cap"


def test_the_sale_opens_only_on_its_own_step() -> None:
    options = gate.Options(mode="max_profit")
    base = {"hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"}

    def report(**outcomes: str) -> dict[str, Any]:
        return {"modes": {name: {"outcome": outcome} for name, outcome in outcomes.items()}}

    needs = (FRONIUS_CONTROL.export_signed_by_charge(), FRONIUS_CONTROL.sale_step)
    assert needs == (False, True)

    def allowed(rep: dict[str, Any], opts: gate.Options = options) -> frozenset[str]:
        return gate.allowed_actions(rep, opts, export_needs_charge=needs[0], export_needs_sale=needs[1])

    assert "export_discharge" not in allowed(report(**base))
    assert "export_discharge" in allowed(report(**base, sale="obeyed"))
    assert "export_discharge" not in allowed(report(**base, sale="not_judgeable:export_cap"))
    assert "export_discharge" not in allowed(report(**base, sale="obeyed"), gate.Options(mode="self_consumption"))
    from custom_components.spotnav.battery.verify import supported_modes  # noqa: PLC0415

    assert "sale" in supported_modes(FRONIUS_CONTROL)


def test_the_routine_runs_the_sale_step_and_fails_it_by_name_far_over_the_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests import test_battery_verify  # noqa: PLC0415
    from tests.test_battery_verify import _outcomes, _verify  # noqa: PLC0415

    monkeypatch.setattr(test_battery_verify, "inputs", lambda *args, **kwargs: inputs(*args, takeover=True, **kwargs))
    for quick in (False, True):
        # The house shown small during the sale (it must not take most of the rate, `verify.SALE_HOUSE_SHARE`): the
        # cap holds the battery at the rate, judged against it.
        executor, plant = _plant()
        verification = _verify(
            executor, plant, quick=quick, modes=("hold", "charge", "discharge_house", "sale"), looks=600,
            sale_house_kw=0.3,
        )
        assert _outcomes(verification) == {
            "hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "sale": "obeyed", "normal": "restored",
        }, quick
        assert verification.report()["modes"]["sale"]["rate_kw"] == 1.0
        assert plant.states == STATES and plant.refused == [] and executor.state.phase == "idle", quick
    # A house above the sale's rate: the battery's own self-consumption, capped at the rate, looks the same as a
    # sale. No export shown, so not judged.
    executor, plant = _plant()
    outcomes = _outcomes(_verify(executor, plant, quick=True, modes=("hold", "sale"), looks=600))
    assert outcomes["sale"] == "not_judgeable:house_covers_sale"
    # WChaMax read on another base than the inverter's own (half of it): the sale forces twice the rate.
    executor, plant = _plant(house_kw=0.0, base_kw=2 * RATED_KW)
    outcomes = _outcomes(_verify(executor, plant, quick=True, modes=("hold", "sale"), looks=600))
    assert outcomes["sale"] == "aborted:not_obeyed:export_discharge:over"
    assert gate.mode_verdict(outcomes["sale"]) == "fail" and plant.states == STATES

