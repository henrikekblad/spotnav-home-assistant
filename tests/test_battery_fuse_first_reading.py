"""After a restart a hand-back waits for a first reading before it writes (the value found may be another system's).
A near fuse ends that wait only while it is near at the look, and only while the battery's own power shows that the
command may still run (it charges, or its power is not known). Every write goes to a fake plant."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

from custom_components.spotnav.battery.commands import SOLIS_CONTROL, SOLIS_RC_STOP
from custom_components.spotnav.battery.executor import ExecState, Executor, StepResult
from custom_components.spotnav.battery.ledger import Ledger
from custom_components.spotnav.battery.monitor import Monitor
from tests import test_battery_deye_control as deye, test_battery_solis_control as solis
from tests.battery_control_fakes import T0, TICK, events, inputs, run, written

NEAR = {"headroom_a": 0.5}


def _solis_restarted() -> tuple[Executor, Any, datetime]:
    """Solis's grid charge, then Home Assistant restarts and its integration has read nothing yet."""
    executor, plant = solis._plant()
    now, _results = solis._run(executor, plant, T0, 8, "grid_charge", 3.0)
    assert executor.state.phase == "active" and plant.reg[43135] == 1
    stored = executor.as_dict()
    again = Executor(
        SOLIS_CONTROL, Ledger.from_dict(stored["ledger"]), Monitor.from_dict(stored["monitor"]),
        state=ExecState.from_dict(stored["state"]),
    )
    again.restart(now)
    plant.unread = True
    return again, plant, now


def _look(executor: Executor, plant: Any, now: datetime, power_kw: float | None, **overrides: Any) -> StepResult:
    given = inputs(plant.at(now), now, None, 0.0, power_kw=0.0, stopping="restart", **overrides)
    given = replace(given, facts=replace(given.facts, power_kw=power_kw))
    result = executor.step(given)
    for op in result.ops:
        plant.apply(op)
    return result


def test_solis_near_the_fuse_another_systems_force_set_while_home_assistant_was_down_is_left_alone() -> None:
    again, plant, now = _solis_restarted()
    plant.outside_force("discharge", 3000)  # another system took the plant: the battery does not charge
    results = []
    for _ in range(3):
        results.append(_look(again, plant, now, -3.0, **NEAR))
        now += TICK
    assert written(results) == [], "the battery does not charge: nothing is written blind, fuse or not"
    plant.unread = False
    for _ in range(4):
        results.append(_look(again, plant, now, -3.0, **NEAR))
        now += TICK
    assert written(results) == [] and events(results, "external") and plant.reg[43135] == 2


def test_solis_near_the_fuse_a_battery_that_charges_or_is_not_read_is_stopped_without_a_first_reading() -> None:
    for power in (3.0, None):
        again, plant, now = _solis_restarted()
        result = _look(again, plant, now, power, **NEAR)
        assert written([result])[0] == ("rc_force", SOLIS_RC_STOP) and plant.reg[43135] == 0, power


def test_solis_the_wait_is_ended_only_while_the_fuse_is_near_at_that_look() -> None:
    again, plant, now = _solis_restarted()
    plant.outside_force("discharge", 3000)
    assert written([_look(again, plant, now, -3.0, **NEAR)]) == []
    # The fuse has room again, and the battery now charges (the other system's own doing): still nothing blind.
    results = [_look(again, plant, now + TICK * (index + 1), 3.0) for index in range(3)]
    assert written(results) == [] and again.state.phase == "restoring"


def test_deye_near_the_fuse_a_limit_set_by_someone_else_while_home_assistant_was_down_is_left_alone() -> None:
    again, plant, now = deye._restarted(found_after="unavailable")
    now, results = run(again, plant, now, 3, None, stopping="restart", **NEAR)
    assert written(results) == [], "a hold's battery does not charge: the first reading is waited for"
    plant.states["discharge_current"] = "50"
    _now, results = run(again, plant, now, 6, None, **NEAR)
    assert written(results) == [] and plant.states["discharge_current"] == "50" and events(results, "external")


def test_a_hold_counts_as_standing_while_the_battery_does_not_discharge() -> None:
    """Deye's hold after a restart, its limit not read yet: a battery that discharges shows the hold is gone and the
    first reading is waited for; one that does not may still be held, and is handed back at once near the fuse."""
    again, plant, now = deye._restarted(found_after="unavailable")
    _now, results = run(again, plant, now, 1, None, stopping="restart", power_kw=-2.0, **NEAR)
    assert written(results) == []
    again, plant, now = deye._restarted(found_after="unavailable")
    _now, results = run(again, plant, now, 1, None, stopping="restart", power_kw=0.0, **NEAR)
    assert written(results) == [("discharge_current", 120.0)]
