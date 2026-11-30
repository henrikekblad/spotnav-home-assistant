"""A near fuse while a charge's stop has not read back, whatever the plan runs next: the plan changes a grid charge
into covering the house, and the first write of that change, which stops the charge, is lost. The fuse must act while
the new action still runs, and hurry its hand-back once it is handed back. Every write goes to a fake plant; nothing
reaches a device."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.spotnav.battery.commands import (
    HUAWEI_CONTROL,
    SIGENERGY_CONTROL,
    SOLAREDGE_CONTROL,
    SOLAX_CONTROL,
    BrandControl,
)
from custom_components.spotnav.battery.executor import Executor, fuse_look_needed
from custom_components.spotnav.battery.ledger import READBACK_DEADLINE_S
from tests.battery_control_fakes import (
    HUAWEI_STATES,
    SIGENERGY_STATES,
    SOLAREDGE_STATES,
    SOLAX_STATES,
    T0,
    TICK,
    FakeBattery,
    events,
    inputs,
    run,
    written,
)

NEAR = {"headroom_a": 0.5}
BRANDS = [
    pytest.param(SOLAREDGE_CONTROL, SOLAREDGE_STATES, id="solaredge"),
    pytest.param(HUAWEI_CONTROL, HUAWEI_STATES, id="huawei"),
    pytest.param(SOLAX_CONTROL, SOLAX_STATES, id="solax"),
    pytest.param(SIGENERGY_CONTROL, SIGENERGY_STATES, id="sigenergy"),
]


def _stop_of_the_change_lost(control: BrandControl, states: dict[str, str]) -> tuple[Executor, FakeBattery, Any, str]:
    """A grid charge that runs, then the plan covers the house: the first write of that change (the charge's stop) is
    dropped. The executor, the plant, the time of the next look and the role dropped."""
    battery = FakeBattery(control, dict(states))
    executor = Executor(control)
    now, _results = run(executor, battery, T0, 20, "grid_charge", 2.0)
    assert executor.state.phase == "active" and executor.state.pending is None
    probe = FakeBattery(control, dict(battery.states))
    stop = Executor(control, state=executor.state).step(inputs(probe, now, "discharge_house")).ops[0].role
    battery.drops = {stop}
    now, results = run(executor, battery, now, 1, "discharge_house")
    assert events(results, "change") and written(results)[0][0] == stop
    assert executor.state.action == "discharge_house" and executor.state.phase == "active"
    return executor, battery, now, stop


@pytest.mark.parametrize(("control", "states"), BRANDS)
def test_a_near_fuse_hands_back_while_the_next_action_runs_and_the_charges_stop_has_not_read_back(
    control: BrandControl, states: dict[str, str]
) -> None:
    executor, battery, now, stop = _stop_of_the_change_lost(control, states)
    assert fuse_look_needed(executor.state, inputs(battery, now, "discharge_house", **NEAR)) == "hand_back"
    assert fuse_look_needed(executor.state, inputs(battery, now, "discharge_house")) is None
    battery.drops = set()
    now, results = run(executor, battery, now, 2, "discharge_house", **NEAR)
    assert [event["reason"] for event in events(results[:1], "hand_back")] == ["fuse_headroom"]
    # In the order of the charge's own hand-back, its stop first. (Huawei's lost write is that same stop: awaited one
    # look more, as any restore, then sent again.)
    first = (stop, *control.peak_first["grid_charge"])
    assert written(results)[0][0] in first and stop in [role for role, _value in written(results)]
    _now, results = run(executor, battery, now, 6, "self_consume")
    assert executor.state.phase == "idle" and not executor.state.holds_snapshot


@pytest.mark.parametrize(("control", "states"), BRANDS)
def test_covering_the_house_whose_change_has_read_back_is_not_handed_back_for_the_fuse(
    control: BrandControl, states: dict[str, str]
) -> None:
    battery = FakeBattery(control, dict(states))
    executor = Executor(control)
    now, _results = run(executor, battery, T0, 20, "grid_charge", 2.0)
    now, _results = run(executor, battery, now, 8, "discharge_house")
    assert executor.state.action == "discharge_house" and executor.state.pending is None
    assert fuse_look_needed(executor.state, inputs(battery, now, "discharge_house", **NEAR)) is None
    _now, results = run(executor, battery, now, 3, "discharge_house", **NEAR)
    assert not events(results, "hand_back") and written(results) == [] and executor.state.phase == "active"


@pytest.mark.parametrize(("control", "states"), BRANDS)
def test_a_near_fuse_hurries_the_hand_back_of_the_next_action_whose_stop_was_lost(
    control: BrandControl, states: dict[str, str]
) -> None:
    """With room the lost change is handed back as a write not taken; the restore of the stop is lost as well. Then
    the headroom goes: the hand-back is of `discharge_house`, and is hurried all the same."""
    executor, battery, now, stop = _stop_of_the_change_lost(control, states)
    looks = int(READBACK_DEADLINE_S / TICK.total_seconds()) + 3
    now, results = run(executor, battery, now, looks, "discharge_house")
    assert executor.state.phase == "restoring" and executor.state.action == "discharge_house"
    assert events(results, "hand_back")[0]["reason"].startswith("write_not_taken")
    assert executor.fuse_send_due(inputs(battery, now + 2 * TICK, "discharge_house", **NEAR))
    battery.drops = set()
    _now, results = run(executor, battery, now, 3, "discharge_house", **NEAR)
    assert stop in [role for role, _value in written(results)], "sent again at once, not at the restore's retry"
    assert events(results, "fuse_near")


@pytest.mark.parametrize(("control", "states"), BRANDS)
def test_the_action_left_is_forgotten_when_its_hand_back_ends(control: BrandControl, states: dict[str, str]) -> None:
    executor, battery, now, _stop = _stop_of_the_change_lost(control, states)
    assert executor.state.leaving == "grid_charge"
    battery.drops = set()
    now, _results = run(executor, battery, now, 2, "discharge_house", **NEAR)
    _now, _results = run(executor, battery, now, 8, "self_consume")
    assert executor.state.phase == "idle" and executor.state.leaving is None
