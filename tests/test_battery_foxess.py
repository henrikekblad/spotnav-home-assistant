"""FoxESS's control recipe (`commands.FOXESS_CONTROL`, `foxess_modbus`) through the executor against a fake inverter
that does what the integration's source says: a hold and a discharge for the house by the current limits in Self
Use, a grid charge in Back-up bounded by the max charge current (the state that stays if Home Assistant stops), a
sale by the integration's Force Discharge bounded by the max discharge current, the hand-backs in an order that never
leaves Back-up on a raised current, a restart mid-charge or mid-sale handed back, another writer left alone, the
families without a work mode or remote control refused by name, and the hardware test with its sale step and its
named failure when Back-up ignores the current. Nothing here has run on a device."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from custom_components.spotnav.battery import optin
from custom_components.spotnav.battery.commands import (
    AMPS_SHARE,
    CONTROLS,
    FOXESS_CONTROL,
    NO_EXPIRY,
    amps_of,
    control_for,
    hardware_test_first,
    table,
)
from custom_components.spotnav.battery.control.by_hand import by_hand_rows
from custom_components.spotnav.battery.executor import ExecState, Executor, preview
from custom_components.spotnav.battery.facts import Management
from custom_components.spotnav.battery.gate import (
    Options,
    allowed_actions,
    expiry_lifts,
    hardware_test_passed,
    mode_verdict,
)
from custom_components.spotnav.battery.ledger import Ledger
from custom_components.spotnav.battery.monitor import Monitor
from custom_components.spotnav.battery.plan_model import (
    ACTION_DISCHARGE_HOUSE,
    ACTION_EXPORT_DISCHARGE,
    ACTION_GRID_CHARGE,
    ACTION_HOLD,
)
from custom_components.spotnav.battery.verify import CHARGE_OVER_CHECKED, supported_modes
from tests.battery_control_fakes import T0, FakeBattery, events, inputs, run, written

SELF_USE = "Self Use"
BACK_UP = "Back-up"
FORCE_DISCHARGE = "Force Discharge"
FEED_IN = "Feed-in First"
#: The owner's settings as found: the limits (A), the integration's Force Discharge power (kW, at the inverter's
#: capacity as the integration sets it before anyone does), the battery's voltage (V).
STATES = {
    "work_mode": SELF_USE, "discharge_current": "25", "charge_current": "25", "discharge_power": "10",
    "volts": "400",
}
ALL_MODES = ("hold", "charge", "discharge_house", "sale")


@dataclass
class Inverter(FakeBattery):
    """A FoxESS hybrid as `foxess_modbus` shows it. Self Use covers the house up to the discharge current; Back-up
    charges at the max charge current times the voltage (or, `ignores_current`, at its full rating); Force Discharge
    puts out the Force Discharge power up to the discharge current. It keeps the work mode it was last given."""

    house_kw: float = 2.0
    ignores_current: bool = False
    full_kw: float = 8.0

    def management(self) -> Management:
        mode = self.states.get("work_mode") or "unknown"
        free = mode == SELF_USE
        return Management(
            "free" if free else "self_managed", "self_consumption" if free else f"work mode:{mode}",
            {"work mode": mode} if "work_mode" not in self.missing else {},
        )

    def _kw(self, role: str) -> float:
        try:
            volts = float(self.states["volts"])
        except ValueError:
            volts = 400.0  # the sensor reads nothing; the battery is still there
        return float(self.states[role]) * volts / 1000.0

    def power_kw(self, action: str | None = None, rate_kw: float = 0.0) -> float:
        if not self.obeys:
            return self.idle_kw
        mode = self.states.get("work_mode", SELF_USE)
        if mode == BACK_UP:
            return self.full_kw if self.ignores_current else min(self._kw("charge_current"), self.full_kw)
        if mode == FORCE_DISCHARGE:
            return -min(float(self.states["discharge_power"]), self._kw("discharge_current"))
        return -min(self.house_kw, self._kw("discharge_current"))


def _inverter(**kwargs: object) -> Inverter:
    """The fake plant as found (the golden traces' rig)."""
    return Inverter(FOXESS_CONTROL, dict(STATES), **kwargs)  # type: ignore[arg-type]


def _plant(**kwargs: object) -> tuple[Executor, Inverter]:
    return Executor(FOXESS_CONTROL), Inverter(FOXESS_CONTROL, dict(STATES), **kwargs)  # type: ignore[arg-type]


def _as_found(plant: Inverter) -> bool:
    return all(plant.states[name] == value for name, value in STATES.items())


def _restarted(executor: Executor) -> Executor:
    stored = executor.as_dict()
    return Executor(
        FOXESS_CONTROL, Ledger.from_dict(stored["ledger"]), Monitor.from_dict(stored["monitor"]),
        state=ExecState.from_dict(stored["state"]),
    )


# --- the recipe ------------------------------------------------------------------------------------------------------


def test_the_recipe_charges_in_back_up_sells_by_force_discharge_and_waits_for_a_hardware_test() -> None:
    assert control_for("foxess") is FOXESS_CONTROL and FOXESS_CONTROL in CONTROLS
    assert set(FOXESS_CONTROL.states) == {ACTION_HOLD, ACTION_DISCHARGE_HOUSE, ACTION_GRID_CHARGE, ACTION_EXPORT_DISCHARGE}
    assert hardware_test_first("foxess") and not FOXESS_CONTROL.field_tested and FOXESS_CONTROL.recipe_rev == 2
    rows = {row["action"]: row["writes"] for row in table() if row["brand"] == "foxess"}
    assert rows[ACTION_HOLD] == {"discharge_current": 0.0}
    assert rows[ACTION_DISCHARGE_HOUSE] == {"charge_current": 0.0}
    assert set(rows[ACTION_GRID_CHARGE]) == {"charge_current", "work_mode"}
    assert rows[ACTION_GRID_CHARGE]["work_mode"] == BACK_UP
    assert set(rows[ACTION_EXPORT_DISCHARGE]) == {"discharge_current", "discharge_power", "work_mode"}
    # The grid charge stays if Home Assistant stops (no expiry, nothing lifts the HA-down cap); the sale's dead-man
    # is the integration's and never lifts anything either.
    assert FOXESS_CONTROL.expiry_by_action[ACTION_GRID_CHARGE] is NO_EXPIRY
    assert FOXESS_CONTROL.expiry.renewer == "integration"
    assert not expiry_lifts(FOXESS_CONTROL.expiry, measured=True, slow=False, fixed_charge=False)
    assert FOXESS_CONTROL.grid_charge_phases == 1 and FOXESS_CONTROL.import_limit is None
    assert FOXESS_CONTROL.sale_step and "sale" in supported_modes(FOXESS_CONTROL)
    assert "foxess" in CHARGE_OVER_CHECKED
    assert optin.ENABLE_KEYS["foxess"] == (
        ("select", "work_mode"), ("number", "max_discharge_current"), ("number", "max_charge_current"),
        ("number", "force_discharge_power"), ("sensor", "invbatvolt"), ("sensor", "batvolt"),
        ("sensor", "invbatvolt_1"), ("sensor", "invbatvolt_2"),
    )
    for domain, key in optin.ENABLE_KEYS["foxess"]:
        assert any(role.match.matches(domain, f"foxess_modbus_{key}") for role in FOXESS_CONTROL.roles), key


def test_the_current_is_the_rates_share_over_the_voltage_split_over_the_inputs() -> None:
    wanted = FOXESS_CONTROL.wanted(ACTION_GRID_CHARGE, 3.0, volts=400.0)
    assert wanted["charge_current"] == 6.7 and wanted["work_mode"] == BACK_UP  # 3000 x 0.9 / 400 = 6.75
    assert 6.7 * 400.0 <= 3000 * AMPS_SHARE
    # Two battery inputs (an H3-Pro with two packs): half per input, so a limit per input never adds up to more.
    assert FOXESS_CONTROL.wanted(ACTION_GRID_CHARGE, 3.0, volts=400.0, inputs=2)["charge_current"] == 3.3
    # A tiny rate still writes the least current, never 0 (which would be a hold).
    assert FOXESS_CONTROL.wanted(ACTION_GRID_CHARGE, 0.01, volts=400.0)["charge_current"] == 0.1
    # No voltage, or one that is none: nothing to write.
    for volts in (None, 0.0, -5.0, float("nan")):
        wanted = FOXESS_CONTROL.wanted(ACTION_GRID_CHARGE, 3.0, volts=volts)
        assert wanted["charge_current"] == amps_of(3.0) and FOXESS_CONTROL.unresolved(wanted) == "voltage_unknown"


# --- the grid charge -------------------------------------------------------------------------------------------------


def test_a_charge_writes_the_current_then_back_up_and_charges_at_the_rate() -> None:
    executor, plant = _plant()
    _now, results = run(executor, plant, T0, 6, ACTION_GRID_CHARGE, 3.0)
    assert written(results) == [("charge_current", 6.7), ("work_mode", BACK_UP)]
    assert plant.states["work_mode"] == BACK_UP and executor.state.phase == "active"
    assert 0.5 * 3.0 < plant.power_kw() <= 3.0


def test_the_current_is_never_raised_above_the_owners_own_limit() -> None:
    executor, plant = _plant()
    plant.states["charge_current"] = "4"
    _now, results = run(executor, plant, T0, 6, ACTION_GRID_CHARGE, 3.0)
    assert ("charge_current", 6.7) not in written(results) and plant.states["charge_current"] == "4"
    assert plant.states["work_mode"] == BACK_UP


def test_two_battery_inputs_halve_the_current() -> None:
    executor, plant = _plant()
    plant.states["volts_2"] = "380"
    _now, results = run(executor, plant, T0, 6, ACTION_GRID_CHARGE, 3.0)
    assert written(results)[0] == ("charge_current", 3.3)


def test_no_voltage_starts_no_charge() -> None:
    executor, plant = _plant()
    plant.states["volts"] = "unknown"
    _now, results = run(executor, plant, T0, 4, ACTION_GRID_CHARGE, 3.0)
    assert written(results) == [] and _as_found_but_volts(plant)
    assert any(event.get("reason") == "voltage_unknown" for event in events(results, "not_started"))


def _as_found_but_volts(plant: Inverter) -> bool:
    return all(plant.states[name] == value for name, value in STATES.items() if name != "volts")


def test_the_hand_back_writes_self_use_first_and_only_then_the_current() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, ACTION_GRID_CHARGE, 3.0)
    _now, results = run(executor, plant, now, 8, None)
    assert written(results) == [("work_mode", SELF_USE), ("charge_current", 25.0)]
    assert _as_found(plant) and executor.state.phase == "idle"


def test_back_up_is_never_left_on_a_raised_current_when_self_use_is_not_taken() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, ACTION_GRID_CHARGE, 3.0)
    plant.drops = {"work_mode"}
    _now, results = run(executor, plant, now, 40, None)
    assert ("charge_current", 25.0) not in written(results)
    assert plant.states["work_mode"] == BACK_UP and plant.states["charge_current"] == "6.7"


def test_a_change_from_a_charge_to_a_hold_stops_back_up_first() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, ACTION_GRID_CHARGE, 3.0)
    _now, results = run(executor, plant, now, 8, ACTION_HOLD)
    ops = written(results)
    assert ops.index(("work_mode", SELF_USE)) < ops.index(("charge_current", 25.0))
    assert plant.states["work_mode"] == SELF_USE and plant.states["discharge_current"] == "0"


def test_a_restart_mid_charge_hands_the_plant_back_from_back_up() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, ACTION_GRID_CHARGE, 3.0)
    again = _restarted(executor)
    again.restart(now)
    _now, results = run(again, plant, now, 10, None, stopping="restart")
    assert written(results) == [("work_mode", SELF_USE), ("charge_current", 25.0)]
    assert _as_found(plant) and again.state.phase == "idle"


def test_a_restart_waits_for_the_work_mode_to_read_and_never_writes_it_blind() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, ACTION_GRID_CHARGE, 3.0)
    again = _restarted(executor)
    again.restart(now)
    plant.states["work_mode"] = "unavailable"
    now, results = run(again, plant, now, 6, None, stopping="restart")
    assert written(results) == []
    plant.states["work_mode"] = BACK_UP
    _now, results = run(again, plant, now, 10, None, stopping="restart")
    assert written(results) == [("work_mode", SELF_USE), ("charge_current", 25.0)] and _as_found(plant)


def test_a_restart_mid_charge_waits_for_the_work_mode_however_long_it_stays_unread() -> None:
    """Back-up has no expiry: SpotNav's own grid charge stays until written. A work mode unread for longer than the
    sale's remote-control window is no reason to give the hand-back up: it waits, writes nothing blind, and hands
    back once the mode reads."""
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, ACTION_GRID_CHARGE, 3.0)
    again = _restarted(executor)
    again.restart(now)
    plant.states["work_mode"] = "unavailable"
    now, results = run(again, plant, now, 60, None, stopping="restart")  # ten minutes
    assert written(results) == [] and "work_mode" not in again.state.given_up
    assert again.state.phase == "restoring"
    plant.states["work_mode"] = BACK_UP
    _now, results = run(again, plant, now, 10, None, stopping="restart")
    assert written(results) == [("work_mode", SELF_USE), ("charge_current", 25.0)] and _as_found(plant)


def test_a_work_mode_unread_for_ten_minutes_is_told_once_with_the_value_to_set_by_hand(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The wait for the work mode goes on, but not silently: after about ten minutes one WARNING, and the card's
    existing by-hand line names the work mode to set (Self Use, as found). It clears itself once the mode reads."""
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, ACTION_GRID_CHARGE, 3.0)
    again = _restarted(executor)
    again.restart(now)
    plant.states["work_mode"] = "unavailable"
    now, _results = run(again, plant, now, 30, None, stopping="restart")  # five minutes
    assert again.command_by_hand(now) == ()
    now, _results = run(again, plant, now, 60, None, stopping="restart")  # fifteen minutes in all
    assert again.command_by_hand(now) == ("work_mode",)
    rows = by_hand_rows(None, again, again.command_by_hand(now))  # type: ignore[arg-type]
    assert rows == [f"{again.state.entities['work_mode']}={SELF_USE}"]
    told = [record for record in caplog.records if "work mode" in record.getMessage() and record.levelname == "WARNING"]
    assert len(told) == 1
    plant.states["work_mode"] = BACK_UP
    now, _results = run(again, plant, now, 10, None, stopping="restart")
    assert again.command_by_hand(now) == () and _as_found(plant)


def test_a_restart_mid_sale_waits_only_the_remote_controls_window() -> None:
    """Force Discharge falls back by itself within its window (Feed-in First): past it nothing of SpotNav's command
    runs, and the mode unread is left alone rather than written blind."""
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 8, ACTION_EXPORT_DISCHARGE, 2.0)
    again = _restarted(executor)
    again.restart(now)
    plant.states["work_mode"] = "unavailable"
    now, results = run(again, plant, now, 6, None, stopping="restart")
    assert ("work_mode", SELF_USE) not in written(results) and "work_mode" not in again.state.given_up
    _now, results = run(again, plant, now, 12, None, stopping="restart")
    # Past the window: the mode left as it is, the hand-back over.
    assert ("work_mode", SELF_USE) not in written(results) and again.state.phase != "restoring"


def test_a_restart_mid_hold_does_not_wait_for_a_work_mode_it_never_wrote() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 4, ACTION_HOLD)
    assert float(plant.states["discharge_current"]) == 0.0
    again = _restarted(executor)
    again.restart(now)
    plant.states["work_mode"] = "unavailable"
    _now, results = run(again, plant, now, 4, None, stopping="restart")
    # The current handed back at once; the mode, never written, is not written (nor waited for).
    assert written(results) == [("discharge_current", 25.0)]
    assert "work_mode" not in again.state.given_up and again.state.phase == "idle"


def test_the_owner_changing_the_mode_while_the_battery_covers_the_house_gets_the_current_back() -> None:
    """A cover of the house writes only the max charge current (0 A); the work mode is not SpotNav's. The owner
    picking another mode meanwhile is left alone, but the 0 A SpotNav wrote is handed back, never left standing."""
    executor, plant = _plant()
    now, results = run(executor, plant, T0, 4, ACTION_DISCHARGE_HOUSE)
    assert written(results) == [("charge_current", 0.0)]
    plant.states["work_mode"] = FEED_IN
    _now, results = run(executor, plant, now, 10, ACTION_DISCHARGE_HOUSE)
    assert ("work_mode", SELF_USE) not in written(results)
    assert ("charge_current", 25.0) in written(results)
    assert plant.states["work_mode"] == FEED_IN and float(plant.states["charge_current"]) == 25.0
    assert events(results, "handed_back") and not events(results, "restore_failed")


def test_another_writers_mode_during_a_charge_is_left_alone_with_the_current() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, ACTION_GRID_CHARGE, 3.0)
    plant.states["work_mode"] = "Peak Shaving"
    _now, results = run(executor, plant, now, 10, ACTION_GRID_CHARGE, 3.0)
    assert written(results) == [] and events(results, "left_alone")
    # The current stays where SpotNav set it: whatever runs, it charges no faster than the rate SpotNav commanded.
    assert plant.states["work_mode"] == "Peak Shaving" and plant.states["charge_current"] == "6.7"


# --- the sale ----------------------------------------------------------------------------------------------------------


def test_a_sale_writes_the_current_and_the_power_then_force_discharge_and_hands_back_self_use_first() -> None:
    executor, plant = _plant()
    now, results = run(executor, plant, T0, 8, ACTION_EXPORT_DISCHARGE, 2.0)
    assert written(results) == [("discharge_current", 4.5), ("discharge_power", 2.0), ("work_mode", FORCE_DISCHARGE)]
    assert plant.power_kw() < 0
    _now, results = run(executor, plant, now, 10, None)
    assert written(results)[0] == ("work_mode", SELF_USE)
    assert _as_found(plant) and executor.state.phase == "idle"


def test_feed_in_first_during_a_sale_is_the_sale_lapsing_and_is_handed_back() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 8, ACTION_EXPORT_DISCHARGE, 2.0)
    plant.states["work_mode"] = FEED_IN  # the integration reloaded: its manager forgot the force, the fallback stays
    _now, results = run(executor, plant, now, 12, None)
    assert events(results, "lapsed") and not events(results, "left_alone")
    assert _as_found(plant)


def test_a_restart_mid_sale_hands_the_plant_back_from_feed_in_first() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 8, ACTION_EXPORT_DISCHARGE, 2.0)
    again = _restarted(executor)
    again.restart(now)
    plant.states["work_mode"] = FEED_IN  # after the restart the select shows the register: the fallback
    _now, results = run(again, plant, now, 12, None, stopping="restart")
    assert written(results)[0] == ("work_mode", SELF_USE) and not events(results, "left_alone")
    assert _as_found(plant) and again.state.phase == "idle"


def test_feed_in_first_during_a_charge_is_someone_elses_and_left_alone() -> None:
    executor, plant = _plant()
    now, _results = run(executor, plant, T0, 6, ACTION_GRID_CHARGE, 3.0)
    plant.states["work_mode"] = FEED_IN
    _now, results = run(executor, plant, now, 10, ACTION_GRID_CHARGE, 3.0)
    assert written(results) == [] and events(results, "left_alone")


# --- families and others' modes ----------------------------------------------------------------------------------------


def test_a_plant_without_a_work_mode_holds_but_never_charges_or_sells() -> None:
    """The H1 LAN: no work mode select. Hold and house run as before; a charge and a sale are refused by name."""
    for action in (ACTION_GRID_CHARGE, ACTION_EXPORT_DISCHARGE):
        executor, plant = _plant(missing={"work_mode"})
        _now, results = run(executor, plant, T0, 4, action, 2.0)
        assert written(results) == []
        assert any(event.get("reason") == "work_mode_missing" for event in events(results, "not_started")), action
    executor, plant = _plant(missing={"work_mode"})
    _now, results = run(executor, plant, T0, 4, ACTION_HOLD)
    assert written(results) == [("discharge_current", 0.0)]


def test_a_plant_without_remote_control_never_charges_or_sells() -> None:
    """EVO, Kuara H3, AIO-H3: no Force Discharge power, the integration has no remote control there."""
    for action in (ACTION_GRID_CHARGE, ACTION_EXPORT_DISCHARGE):
        executor, plant = _plant(missing={"discharge_power"})
        _now, results = run(executor, plant, T0, 4, action, 2.0)
        assert written(results) == []
        assert any(event.get("reason") == "no_remote_control" for event in events(results, "not_started")), action


def test_a_plant_in_another_work_mode_is_left_alone() -> None:
    for mode in (FEED_IN, BACK_UP, "Peak Shaving", "Force Charge", FORCE_DISCHARGE):
        for action in (ACTION_HOLD, ACTION_GRID_CHARGE, ACTION_EXPORT_DISCHARGE):
            executor, plant = _plant()
            plant.states["work_mode"] = mode
            _now, results = run(executor, plant, T0, 4, action, 2.0)
            assert written(results) == [], (mode, action)


def test_the_hold_and_the_house_are_as_before() -> None:
    executor, plant = _plant()
    now, results = run(executor, plant, T0, 4, ACTION_HOLD)
    assert written(results) == [("discharge_current", 0.0)]
    now, results = run(executor, plant, now, 6, ACTION_DISCHARGE_HOUSE)
    assert sorted(written(results)) == [("charge_current", 0.0), ("discharge_current", 25.0)]
    _now, results = run(executor, plant, now, 8, None)
    assert _as_found(plant) and executor.state.phase == "idle" and not executor.state.holds_snapshot


def test_the_shadow_shows_what_a_charge_would_write_and_writes_nothing() -> None:
    _executor, plant = _plant()
    seen = preview(FOXESS_CONTROL, inputs(plant, T0, ACTION_GRID_CHARGE, 3.0))
    assert seen.blocker is None
    assert [(op.role, op.value) for op in seen.writes] == [("charge_current", 6.7), ("work_mode", BACK_UP)]
    assert plant.writes == []


# --- the hardware test -------------------------------------------------------------------------------------------------


def test_the_hardware_test_runs_every_step_with_the_sale_and_leaves_the_plant_as_found() -> None:
    from tests.test_battery_verify import _outcomes, _verify  # noqa: PLC0415

    for quick in (True, False):
        executor, plant = _plant()
        verification = _verify(executor, plant, quick=quick, modes=ALL_MODES, looks=800, sale_house_kw=0.3)
        outcomes = _outcomes(verification)
        assert outcomes == {
            "hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "sale": "obeyed", "normal": "restored",
        }, (quick, outcomes)
        assert _as_found(plant) and executor.state.phase == "idle"
        assert hardware_test_passed(verification.report(), supported_modes(FOXESS_CONTROL))


def test_a_back_up_that_ignores_the_current_fails_the_charge_step_by_name() -> None:
    from tests.test_battery_verify import _outcomes, _verify  # noqa: PLC0415

    executor, plant = _plant(ignores_current=True)
    outcomes = _outcomes(_verify(executor, plant, quick=True, modes=ALL_MODES, looks=800))
    assert outcomes["charge"] == "aborted:not_obeyed:grid_charge:over", outcomes
    assert mode_verdict(outcomes["charge"]) == "fail"
    assert plant.states["work_mode"] == SELF_USE and plant.states["charge_current"] == "25"


def test_the_sale_opens_only_on_its_own_step() -> None:
    options = Options(mode="max_profit")

    def report(**outcomes: str) -> dict[str, object]:
        return {"modes": {name: {"outcome": outcome} for name, outcome in outcomes.items()}}

    base = {"hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"}
    assert ACTION_EXPORT_DISCHARGE not in allowed_actions(report(**base), options, export_needs_sale=True)
    assert ACTION_EXPORT_DISCHARGE in allowed_actions(report(**base, sale="obeyed"), options, export_needs_sale=True)
    # A charge step that failed (Back-up ignored the current) never opens a grid charge.
    failed = {**base, "charge": "aborted:not_obeyed:grid_charge:over"}
    assert ACTION_GRID_CHARGE not in allowed_actions(report(**failed), options, export_needs_sale=True)


# --- a 3.0 plant after the force came in (the rule that a new kind of command waits for a person's test) --------------


def test_a_plant_tested_on_the_limits_keeps_the_charge_and_the_sale_closed_until_a_persons_test() -> None:
    """A FoxESS plant whose person's hardware test passed on the 3.0 limits recipe (hold and house; no grid charge or
    sale step then): the force recipe's grid charge and sale stay closed for the plan and the routine, while the hold
    and the house run on, until a person's test runs and passes them."""
    from custom_components.spotnav.battery.control.gate_record import GateRecord  # noqa: PLC0415
    from custom_components.spotnav.battery.facts import BatteryFacts  # noqa: PLC0415

    assert control_for("foxess") is FOXESS_CONTROL and FOXESS_CONTROL.hardware_test_first

    class Plant(GateRecord):
        def __init__(self, report_modes: dict[str, str]) -> None:
            self.facts = BatteryFacts(brand="foxess")
            self.hardware_brands = ["foxess"]
            self.hardware_modes: dict[str, list[str]] = {}
            self.reports = {"A | x 1": {"brand": "foxess", "modes": {
                mode: {"outcome": outcome} for mode, outcome in report_modes.items()
            }}}

        def _supported_modes(self) -> frozenset[str]:
            return supported_modes(FOXESS_CONTROL)

    # Recorded at the person's test (3.0: hold and house), and read from a 3.0-era report (charge skipped).
    for plant in (Plant({}), Plant({"hold": "obeyed", "charge": "skipped", "discharge_house": "obeyed"})):
        if not plant.reports["A | x 1"]["modes"]:
            plant.hardware_modes = {"foxess": ["discharge_house", "hold"]}
        assert plant.unshown_modes() == {"charge", "sale"}
        assert plant.closed_actions() == {ACTION_GRID_CHARGE, ACTION_EXPORT_DISCHARGE}
    # A person's test that ran and passed the charge and the sale opens them.
    plant = Plant({})
    plant.hardware_modes = {"foxess": sorted(plant._test_modes())}
    assert plant.unshown_modes() == frozenset() and plant.closed_actions() == frozenset()
